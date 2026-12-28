"""Stateless hardware checks for the node inventory."""
import re

from ..host import run_host


def parse_hy_smi(output, max_vram_pct=5):
    if not output or not output.strip():
        return {'ok': False, 'reason': 'hy-smi output empty', 'busy': [], 'gpus': 0}
    busy = []
    gpus = 0
    for line in output.splitlines():
        parts = line.split()
        if len(parts) >= 6 and re.fullmatch(r'[0-7]', parts[0]) and parts[5].endswith('%'):
            gpus += 1
            vram = int(parts[5].rstrip('%'))
            if vram >= max_vram_pct:
                busy.append(f'HCU{parts[0]}={vram}%')
    if gpus == 0:
        return {'ok': False, 'reason': 'no GPU rows parsed from hy-smi', 'busy': [], 'gpus': 0}
    if busy:
        return {'ok': False, 'reason': 'GPU_BUSY: ' + ', '.join(busy), 'busy': busy, 'gpus': gpus}
    return {'ok': True, 'reason': 'free', 'busy': [], 'gpus': gpus}


def parse_clock_info(output, expected_mhz=None, require_manual=True):
    text = output or ''
    if not text.strip():
        return {'ok': False, 'reason': 'clock output empty'}
    levels = re.findall(r'\b(manual|auto)\b', text, flags=re.IGNORECASE)
    if require_manual and (not levels or any(mode.lower() != 'manual' for mode in levels)):
        return {'ok': False, 'reason': f'clock mode not manual: {sorted(set(levels)) or ["unknown"]}'}
    if expected_mhz is not None:
        # --showclocks also reports memory, fabric and PCIe frequencies.
        if 'clock level:' in text.lower():
            sclk = re.findall(r'HCU\[(\d+)\]\s*:\s*sclk clock level:[^\n]*?\((\d+)\s*MHz\)', text, re.I)
            cards = {str(i) for i in range(8)}
            if {card for card, _ in sclk} != cards:
                return {'ok': False, 'reason': 'incomplete eight-card sclk output'}
            manual = re.findall(r'HCU\[(\d+)\]\s*:\s*Performance Level:\s*manual\b', text, re.I)
            if require_manual and set(manual) != cards:
                return {'ok': False, 'reason': 'not all eight cards report manual mode'}
            freqs = [int(freq) for _, freq in sclk]
        else:
            freqs = [int(m) for m in re.findall(r'(\d{3,4})\s*MHz', text, flags=re.IGNORECASE)]
        if not freqs or any(freq != int(expected_mhz) for freq in freqs):
            return {'ok': False, 'reason': f'clock mhz mismatch (expected {expected_mhz}, got {freqs or ["unknown"]})'}
    return {'ok': True, 'reason': 'ok'}


def probe_node(node, require_gpu=None, require_manual_mhz=None, max_vram_pct=5, runner=None):
    run_cmd = runner or run_host
    smi = run_cmd(node, "/opt/hyhal/bin/hy-smi 2>/dev/null | grep -E '^[0-7] '", timeout=15)
    checks = {'vram': parse_hy_smi(smi.stdout if smi.returncode == 0 else '', max_vram_pct)}
    if require_gpu:
        product = run_cmd(node, "/opt/hyhal/bin/hy-smi --showproductname 2>/dev/null", timeout=15)
        matches = product.returncode == 0 and require_gpu.lower() in (product.stdout or '').lower()
        checks['gpu_model'] = {
            'ok': matches,
            'expected': require_gpu,
            'reason': 'ok' if matches else 'gpu model mismatch',
        }
    if require_manual_mhz is not None:
        command = '/opt/hyhal/bin/hy-smi --showperflevel'
        clock = run_cmd(node, f'{command} --showsclk 2>/dev/null', timeout=15)
        if clock.returncode or 'mhz' not in clock.stdout.lower():
            clock = run_cmd(node, f'{command} --showclocks 2>/dev/null', timeout=15)
        checks['clock'] = parse_clock_info(clock.stdout if clock.returncode == 0 else '', require_manual_mhz)
    return checks
