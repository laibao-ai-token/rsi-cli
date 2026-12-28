#!/usr/bin/env python3
"""Run a warmed single-P benchmark, optionally followed by matched profiling."""

import argparse
import asyncio
import gzip
import json
import os
import random
import re
import signal
import statistics
import time
import uuid
from dataclasses import asdict, dataclass
from pathlib import Path

import aiohttp


PROFILE_STEPS = 5
TOKEN_BUDGET = 32768
# Kineto also mirrors a CPU annotation as gpu_user_annotation on multiple streams.
EXECUTE_MARKER = re.compile(
    rb'"cat"\s*:\s*"user_annotation"\s*,\s*"name"\s*:\s*"(execute_context_[^"]+)"'
    rb'[^{}]{0,256}?"dur"\s*:\s*([0-9.eE+-]+)\s*[,}]'
)
PREFILL_STEP = re.compile(r'execute_context_([0-9]+)\(([0-9]+)\)_generation_0\(0\)')


@dataclass
class RequestResult:
    input_len: int = 0
    output_len: int = 0
    cached_tokens: int | None = None
    ttft_ms: float | None = None
    error: str = ""
    status: str = 'skipped'


def json_bytes(value):
    return json.dumps(value, separators=(",", ":")).encode()


def save_json(path, value):
    tmp = path.with_suffix(path.suffix + ".tmp")
    with tmp.open('w') as stream:
        json.dump(value, stream, indent=2, allow_nan=False)
        stream.write('\n')
        stream.flush()
        os.fsync(stream.fileno())
    tmp.replace(path)


def check_trace(path):
    # Kineto can emit multi-GB traces. Scan in chunks without loading the JSON.
    markers = {
        'events': re.compile(rb'"traceEvents"\s*:\s*\['),
        'gpu_kernel': re.compile(rb'"cat"\s*:\s*"kernel"'),
        'stack': re.compile(rb'"cat"\s*:\s*"python_function"|"Call stack"\s*:\s*"[^"\r\n]'),
    }
    found = set()
    steps = []
    durations_us = []
    size = path.stat().st_size
    opener = gzip.open if path.suffix == '.gz' else open
    with opener(path, 'rb') as stream:
        tail = b''
        while chunk := stream.read(4 * 1024 * 1024):
            data = tail + chunk
            found.update(key for key, pattern in markers.items()
                         if key not in found and pattern.search(data))
            # Retain split annotations, counting each only as its end arrives.
            for match in EXECUTE_MARKER.finditer(data):
                if match.end() > len(tail):
                    steps.append(match[1].decode('ascii', errors='replace'))
                    durations_us.append(float(match[2]))
            tail = data[-512:]
    loads, requests = [], []
    for step in steps:
        match = PREFILL_STEP.fullmatch(step)
        requests.append(int(match[1]) if match else None)
        loads.append(int(match[2]) if match and int(match[1]) > 0 else None)
    return {'file': path.name, 'bytes': size, **{key: key in found for key in markers},
            'execute_context': steps, 'context_tokens': loads,
            'context_requests': requests, 'execute_cpu_us': durations_us,
            'full_budget_steps': loads.count(TOKEN_BUDGET),
            'closed': tail.rstrip().endswith(b'}')}


async def check_response(response):
    if response.status != 200:
        detail = (await response.content.read(400)).decode(errors='replace')
        raise RuntimeError(f'HTTP {response.status}: {detail}')


async def benchmark(args, tokens, session):
    total = args.input_len
    cached = args.cached_tokens
    rng = random.Random(args.seed)
    prefix = rng.choices(tokens, k=cached)
    count = args.num_prompts
    starts = rng.sample(tokens, 2 * count + 1)
    # Prime the last full prefix block, or warm up a separate full-length cold prompt.
    warmup_prompt = prefix + [starts[0]]
    if not cached:
        warmup_prompt.extend(rng.choices(tokens, k=total - 1))

    def make_tails():
        return [rng.choices(tokens, k=total - cached - 1) for _ in range(count)]

    def suffixes(group, tails):
        return [json_bytes([start] + tail)[1:] for start, tail in zip(group, tails)]

    # Pair the 64K tails across batches. Cold batches use disjoint first tokens
    # and independent tails so even the first cache block cannot match.
    tails = make_tails()
    smoke_suffixes = suffixes(starts[1:count + 1], tails)
    prof_suffixes = suffixes(starts[count + 1:], tails if cached else make_tails())
    base_url = args.base_url.rstrip('/')
    completions = base_url + '/v1/completions'
    smoke_log = (args.output_file.with_name('bench.log') if args.profile_only
                 else args.smoke_output_file.with_name('smoke.log'))

    def stream_head(options):
        head = json_bytes(dict(options, stream=True, stream_options={'include_usage': True}))[:-1]
        return head + b',"prompt":' + json_bytes(prefix)[:-1] + (b',' if prefix else b'')

    async def prepare(session, round_tag=None):
        options = dict(model=args.served_model_name, max_tokens=args.output_len, temperature=0.6,
                       top_p=0.95, ignore_eos=True, add_special_tokens=False,
                       cache_salt=uuid.uuid4().hex)
        body_head = stream_head(options)
        common = dict(backend='vllm', seed=args.seed, cache_salt=options['cache_salt'],
                      num_prompts=count, max_concurrency=args.max_concurrency,
                      target_input_len=total, target_output_len=args.output_len,
                      target_cached_tokens=cached)
        report = dict(common, profiling=False, warmup=None, errors=[])
        if round_tag:
            log(smoke_log, f'=== Round {round_tag} ===')
        try:
            log(smoke_log, f'Sending cold warmup ({len(warmup_prompt)} input tokens)')
            warmup_options = options if cached else dict(options, cache_salt=uuid.uuid4().hex)
            async with session.post(completions, data=json_bytes(dict(
                warmup_options, prompt=warmup_prompt, stream=False,
            ))) as response:
                await check_response(response)
                warmup = await response.json()
            usage = warmup.get('usage') or {}
            report['warmup'] = usage
            warm_cached = (usage.get('prompt_tokens_details') or {}).get('cached_tokens')
            if (type(usage.get('prompt_tokens')) is not int or usage['prompt_tokens'] != len(warmup_prompt)
                    or type(usage.get('completion_tokens')) is not int or usage['completion_tokens'] != args.output_len
                    or (not cached and warm_cached is None)
                    or (warm_cached is not None and (type(warm_cached) is not int or warm_cached != 0))):
                raise RuntimeError(f'Unexpected cold warmup usage: {usage}')
            log(smoke_log, 'Cold warmup completed')
        except (Exception, asyncio.CancelledError) as error:
            report['errors'].append(f'warmup: {type(error).__name__}: {error}')
        return report, options, body_head, common

    async def execute_unprofiled_round(session, out_file, round_tag=None):
        report, options, body_head, common = await prepare(session, round_tag)
        batch = None
        if not report['errors']:
            batch = await run_batch(session, args, completions, body_head, smoke_suffixes, smoke_log)
        passed = save_batch(report, batch, out_file, smoke_log)
        return passed, report, options, body_head, common

    if args.bench_only and (args.warmup_rounds > 0 or args.formal_rounds > 1):
        warmup_durations = []
        for w_idx in range(args.warmup_rounds):
            w_out = args.warmup_output_file or args.smoke_output_file.with_name(f'warmup_round_{w_idx + 1}.json')
            passed, rep, _, _, _ = await execute_unprofiled_round(
                session, w_out, f'warmup {w_idx + 1}/{args.warmup_rounds}',
            )
            if not passed:
                log(smoke_log, f'Warmup round {w_idx + 1} failed')
                return 1
            warmup_durations.append(rep['duration'])

        formal_reports = []
        for f_idx in range(args.formal_rounds):
            f_out = args.smoke_output_file.with_name(f'formal_round_{f_idx + 1}.json')
            passed, rep, _, _, _ = await execute_unprofiled_round(
                session, f_out, f'formal {f_idx + 1}/{args.formal_rounds}',
            )
            if not passed:
                save_json(args.smoke_output_file, rep)
                log(smoke_log, f'Formal round {f_idx + 1} failed')
                return 1
            formal_reports.append(rep)

        ordered = sorted(formal_reports, key=lambda r: r['request_throughput'])
        winner = dict(ordered[len(ordered) // 2])
        f_durs = [r['duration'] for r in formal_reports]
        f_rps = [r['request_throughput'] for r in formal_reports]
        f_ttft = [r['mean_ttft_ms'] for r in formal_reports]
        med_dur = winner['duration']
        spread_pct = ((max(f_durs) - min(f_durs)) / med_dur * 100.0) if med_dur else 0.0
        winner['multi_round'] = {
            'warmup_rounds': args.warmup_rounds,
            'formal_rounds': args.formal_rounds,
            'warmup_durations': warmup_durations,
            'formal_durations': f_durs,
            'formal_rps': f_rps,
            'formal_mean_ttft_ms': f_ttft,
            'median_duration': med_dur,
            'median_rps': winner['request_throughput'],
            'spread_pct': spread_pct,
        }
        save_json(args.smoke_output_file, winner)
        log(
            smoke_log,
            f"Multi-round summary: warmup={[round(x, 2) for x in warmup_durations]} "
            f"formal={[round(x, 2) for x in f_durs]} median={med_dur:.2f}s "
            f"({winner['request_throughput']:.2f} req/s) spread={spread_pct:.2f}%",
        )
        return 0

    if args.profile_only:
        # Earlier prefixes can be evicted by the other scenario. Prime a new
        # salt outside the capture, without replaying a performance batch.
        smoke, options, body_head, common = await prepare(session)
        if smoke['errors']:
            smoke.update(profiling=True, traces=[], profiler={})
            save_batch(smoke, None, args.output_file, smoke_log)
            return 1
    else:
        passed, smoke, options, body_head, common = await execute_unprofiled_round(
            session, args.smoke_output_file,
        )
        if not passed:
            log(smoke_log, 'Unprofiled batch failed')
            return 1
        if args.bench_only:
            return 0

    prof_log = args.output_file.with_name('bench.log')
    if not cached:
        options['cache_salt'] = common['cache_salt'] = uuid.uuid4().hex
        body_head = stream_head(options)
    lifecycle = {}
    prof = dict(common, profiling=True, warmup=smoke['warmup'], profiler=lifecycle, traces=[], errors=[])
    trace_glob = '*.pt.trace.json*'
    existing = set(args.trace_dir.glob(trace_glob))
    prof_batch = None
    try:
        await profile(session, base_url, 'start_profile', lifecycle, prof_log)
        # The worker caps collection. Drain all requests before the next scenario.
        prof_batch = await run_batch(session, args, completions, body_head,
                                     prof_suffixes, prof_log)
    except (Exception, asyncio.CancelledError) as error:
        prof['errors'].append(f'profiled batch: {type(error).__name__}: {error}')
    finally:
        # A failed start response can still leave workers profiling.
        await stop_and_flush(session, base_url, prof, prof_log)

    prof['trace_dir'] = str(args.trace_output_dir or args.trace_dir)
    prof['expected_steps'] = PROFILE_STEPS
    prof['token_budget'] = TOKEN_BUDGET
    for path in sorted(set(args.trace_dir.glob(trace_glob)) - existing):
        try:
            # Both captures use the same server directory. Only relocate this delta.
            if args.trace_output_dir:
                path = path.rename(args.trace_output_dir / path.name)
            trace = check_trace(path)
            prof['traces'].append(trace)
            if not all(trace[key] for key in ('events', 'gpu_kernel', 'stack', 'closed')):
                prof['errors'].append(f'Trace does not contain complete GPU and stack data: {path.name}')
            loads = trace['context_tokens']
            log(prof_log, f'{path.name}: context_tokens={loads}, '
                          f'full_budget_steps={trace["full_budget_steps"]}/{PROFILE_STEPS}')
            if len(loads) != PROFILE_STEPS or not all(n is not None and 0 < n <= TOKEN_BUDGET for n in loads):
                prof['errors'].append(f'Expected {PROFILE_STEPS} nonempty prefill steps in '
                                      f'{path.name}, got {trace["execute_context"]}')
            elif trace['execute_context'] != prof['traces'][0]['execute_context']:
                prof['errors'].append(f'Worker step annotations disagree: {path.name}')
        except (OSError, EOFError, ValueError) as error:
            prof['errors'].append(f'Cannot read trace {path.name}: {error}')
    if len(prof['traces']) != args.expected_traces:
        prof['errors'].append(f'Expected {args.expected_traces} new worker traces, got {len(prof["traces"])}')
    # Kineto names files <worker>.<timestamp>.pt.trace.json[.gz].
    workers = {trace['file'].split('.', 1)[0] for trace in prof['traces']}
    if len(workers) != len(prof['traces']):
        prof['errors'].append('Multiple traces from the same worker')
    # A valid capture can still contain a partially filled batch. Keep it for diagnosis.
    prof['full_load_window'] = not prof['errors'] and all(
        trace['full_budget_steps'] == PROFILE_STEPS for trace in prof['traces']
    )
    log(prof_log, f'All workers at {TOKEN_BUDGET} tokens for {PROFILE_STEPS} steps: '
                  f'{prof["full_load_window"]}')
    if save_batch(prof, prof_batch, args.output_file, prof_log):
        return 0
    # Do not start another capture if the previous stop RPC did not complete.
    return 2 if 'error' in lifecycle.get('stop_profile', {}) else 1


def log(path, message):
    with path.open('a') as stream:
        print(message, file=stream)
    print(message, flush=True)


async def profile(session, base_url, action, lifecycle, log_path):
    record = lifecycle[action] = {'status': None}
    try:
        async with session.post(base_url + '/' + action) as response:
            record['status'] = response.status
            await check_response(response)
            await response.read()
    except (Exception, asyncio.CancelledError) as error:
        record['error'] = f'{type(error).__name__}: {error}'
        raise
    log(log_path, f'{action}: HTTP {record["status"]}')


async def stop_and_flush(session, base_url, report, log_path):
    stop = asyncio.create_task(profile(session, base_url, 'stop_profile', report['profiler'], log_path))
    # A signal during the stop RPC must still let the workers finish exporting.
    while True:
        try:
            await asyncio.shield(stop)
            return
        except asyncio.CancelledError:
            report['errors'].append('Interrupted while stopping profiler')
            if stop.cancelled():
                return
        except Exception as error:
            report['errors'].append(f'stop profiler: {type(error).__name__}: {error}')
            return


async def run_batch(session, args, completions, body_head, suffixes, log_path):
    active = peak = 0
    results = [RequestResult() for _ in suffixes]
    errors = []

    async def request(index, suffix):
        nonlocal active, peak
        body = body_head + suffix + b'}'
        results[index] = RequestResult(status='failed', error='request did not finish')
        active += 1
        peak = max(peak, active)
        started = time.perf_counter()
        first_token = usage = None
        done = False
        try:
            async with session.post(completions, data=body) as response:
                await check_response(response)
                async for line in response.content:
                    if not line.startswith(b'data:'):
                        continue
                    event = line[5:].strip()
                    if event == b'[DONE]':
                        done = True
                        break
                    data = json.loads(event)
                    if data.get('error'):
                        raise RuntimeError(data['error'])
                    if first_token is None and data.get('choices'):
                        first_token = (time.perf_counter() - started) * 1000
                    if data.get('usage') is not None:
                        usage = data['usage']
                if not done or first_token is None or usage is None:
                    raise RuntimeError('Incomplete vLLM stream: expected a token, final usage and [DONE]')
                # Save usage before the HTTP context exits, which can itself await.
                results[index] = RequestResult(
                    status='completed',
                    input_len=usage['prompt_tokens'], output_len=usage['completion_tokens'],
                    cached_tokens=(usage.get('prompt_tokens_details') or {}).get('cached_tokens'),
                    ttft_ms=first_token,
                )
        except (aiohttp.ClientError, TimeoutError, ValueError, KeyError, TypeError,
                AttributeError, RuntimeError) as error:
            results[index] = RequestResult(status='failed', error=f'{type(error).__name__}: {error}')
        finally:
            active -= 1

    log(log_path, f'Formal batch dispatching (up to {len(suffixes)} requests, c{args.max_concurrency})')
    started = time.perf_counter()
    try:
        async with asyncio.timeout(args.timeout):
            async with asyncio.TaskGroup() as requests:
                pending = set()
                next_index = 0
                while True:
                    while len(pending) < args.max_concurrency and next_index < len(suffixes):
                        pending.add(requests.create_task(request(next_index, suffixes[next_index])))
                        next_index += 1
                    if not pending:
                        break
                    _, pending = await asyncio.wait(
                        pending, return_when=asyncio.FIRST_COMPLETED,
                    )
    except (Exception, asyncio.CancelledError) as error:
        errors.append(f'Formal batch: {type(error).__name__}: {error}')
    return results, time.perf_counter() - started, peak, errors


def save_batch(report, batch, output_file, log_path):
    count = report['num_prompts']
    errors = report['errors']
    if batch is None:
        results = [RequestResult() for _ in range(count)]
        duration, peak = None, 0
    else:
        results, duration, peak, batch_errors = batch
        errors.extend(batch_errors)
    wrong_usage = [i for i, item in enumerate(results) if item.status == 'completed' and (
        type(item.input_len) is not int or item.input_len != report['target_input_len']
        or type(item.output_len) is not int or item.output_len != report['target_output_len']
        or type(item.cached_tokens) is not int or item.cached_tokens != report['target_cached_tokens'])]
    for index in wrong_usage:
        results[index].status = 'failed'
        results[index].error = 'response usage does not match the token contract'
    completed = [item for item in results if item.status == 'completed']
    failed = sum(item.status == 'failed' for item in results)
    canceled = sum(item.status == 'canceled' for item in results)
    skipped = sum(item.status == 'skipped' for item in results)
    if batch is not None and len(completed) != count:
        errors.append(f'Expected {count} valid completions, got {len(completed)}')
    if failed:
        errors.append(f'{failed} request(s) failed, including {len(wrong_usage)} token contract mismatch(es)')

    ttfts = [item.ttft_ms for item in completed]
    p95 = (statistics.quantiles(ttfts, n=100, method='inclusive')[94]
           if len(ttfts) > 1 else next(iter(ttfts), None))
    input_tokens = sum(item.input_len for item in completed if type(item.input_len) is int)
    output_tokens = sum(item.output_len for item in completed if type(item.output_len) is int)
    cached_tokens = (sum(item.cached_tokens for item in completed)
                     if completed and all(type(item.cached_tokens) is int for item in completed) else None)
    uncached_tokens = input_tokens - cached_tokens if cached_tokens is not None else None
    report.update(
        duration=duration, target=count, dispatched=count - skipped, completed=len(completed),
        failed=failed, canceled=canceled, skipped=skipped, cutoff=False,
        max_concurrent_requests=peak, mean_ttft_ms=statistics.mean(ttfts) if ttfts else None,
        p95_ttft_ms=p95, total_input_tokens=input_tokens, total_output_tokens=output_tokens,
        total_cached_tokens=cached_tokens, total_uncached_input_tokens=uncached_tokens,
        cache_hit_rate_pct=100 * cached_tokens / input_tokens if cached_tokens is not None and input_tokens else None,
        request_throughput=len(completed) / duration if duration else None,
        input_throughput=input_tokens / duration if duration else None,
        uncached_input_throughput=uncached_tokens / duration if duration and uncached_tokens is not None else None,
        output_throughput=output_tokens / duration if duration else None,
        total_throughput=(input_tokens + output_tokens) / duration if duration else None,
        wrong_usage_indices=wrong_usage, requests=[asdict(item) for item in results],
        passed=not errors,
    )
    save_json(output_file, report)
    summary = (f'{len(completed)}/{count} completed, '
               f'cache_hit_pct={report["cache_hit_rate_pct"]}, wrong_usage={len(wrong_usage)}')
    if report['profiling']:
        log(log_path, f'Profiler batch (diagnostic): target={count}, dispatched={count - skipped}, '
                      f'completed={len(completed)}, failed={failed}, canceled={canceled}, '
                      f'skipped={skipped}, cache_hit_pct={report["cache_hit_rate_pct"]}, '
                      f'wrong_usage={len(wrong_usage)}, traces={len(report["traces"])}')
    else:
        log(log_path, f'Smoke batch: {summary}, duration={duration}, '
                      f'mean_ttft_ms={report["mean_ttft_ms"]}, req/s={report["request_throughput"]}')
    for error in errors:
        log(log_path, error)
    return report['passed']


async def run(cases, tokens):
    loop = asyncio.get_running_loop()
    task = asyncio.current_task()
    loop.add_signal_handler(signal.SIGTERM, task.cancel)
    try:
        first = cases[0]
        async with aiohttp.ClientSession(
            headers={'Content-Type': 'application/json'},
            connector=aiohttp.TCPConnector(limit=first.max_concurrency),
            timeout=aiohttp.ClientTimeout(total=first.timeout),
        ) as session:
            for args in cases:
                status = await benchmark(args, tokens, session)
                if status:
                    return status
            return 0
    finally:
        loop.remove_signal_handler(signal.SIGTERM)


def parse_case(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument('--base-url', required=True)
    parser.add_argument('--model', required=True, help='Local model/tokenizer path')
    parser.add_argument('--served-model-name', required=True)
    for name in ('input-len', 'cached-tokens', 'num-prompts', 'max-concurrency', 'output-len',
                 'seed', 'timeout'):
        parser.add_argument('--' + name, type=int, required=True)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument('--profile-only', action='store_true', help='Prepare a fresh cache and capture one diagnostic batch')
    mode.add_argument('--bench-only', action='store_true', help='Skip the profiler batch')
    parser.add_argument('--warmup-rounds', type=int, default=0, help='Seamless in-process warmup rounds (--bench-only)')
    parser.add_argument('--formal-rounds', type=int, default=1, help='Seamless in-process formal rounds; median written to --smoke-output-file')
    parser.add_argument('--warmup-output-file', type=Path, help='Where to save the warmup round report')
    parser.add_argument('--expected-traces', type=int)
    parser.add_argument('--smoke-output-file', type=Path)
    parser.add_argument('--output-file', type=Path, help='Profiler batch result')
    parser.add_argument('--trace-dir', type=Path)
    parser.add_argument('--trace-output-dir', type=Path, help='Move only newly exported traces here')
    parser.add_argument('--server-log', help=argparse.SUPPRESS)  # Legacy client invocations.
    parser.add_argument('--next-case', nargs=argparse.REMAINDER,
                        help='Run another performance case with the same server and tokenizer')
    args = parser.parse_args(argv)
    if args.next_case is not None and (not args.bench_only or not args.next_case):
        parser.error('--next-case requires --bench-only and another set of case options')
    if not args.profile_only and not args.smoke_output_file:
        parser.error('Performance requires --smoke-output-file')
    if args.warmup_rounds < 0 or args.formal_rounds < 1:
        parser.error('Invalid round counts')
    if not args.bench_only and not (args.output_file and args.trace_dir
                                    and args.expected_traces and args.expected_traces > 0):
        parser.error('Profiling requires --output-file, --trace-dir and positive --expected-traces')
    if not (0 <= args.cached_tokens < args.input_len and args.num_prompts > 0
            and 0 < args.max_concurrency <= args.num_prompts
            and args.output_len > 0
            and args.timeout > 0):
        parser.error('Invalid token, batch, trace or timeout settings')
    return args


def main():
    first = parse_case()
    cases = [first]
    if first.next_case:
        second = parse_case(['--base-url', first.base_url, '--model', first.model,
                             '--served-model-name', first.served_model_name, '--bench-only', *first.next_case])
        shared = ('model', 'base_url', 'served_model_name', 'max_concurrency', 'timeout')
        if second.next_case or any(getattr(second, key) != getattr(first, key) for key in shared):
            raise ValueError('Both cases must share the server, model, concurrency and timeout')
        if second.smoke_output_file.parent == first.smoke_output_file.parent:
            raise ValueError('Each performance case needs a separate result directory')
        cases.append(second)

    from vllm.tokenizers import get_tokenizer

    tokenizer = get_tokenizer(first.model)
    special_ids = set(tokenizer.all_special_ids)
    tokens = [token for token in range(tokenizer.vocab_size) if token not in special_ids]
    return asyncio.run(run(cases, tokens))


if __name__ == '__main__':
    raise SystemExit(main())
