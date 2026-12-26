"""Download public files only. Check LFS SHA256 or Git blob ID against the pinned HF tree."""
import argparse
from concurrent.futures import ThreadPoolExecutor
import hashlib
from pathlib import Path
import shutil
import subprocess

HERE = Path(__file__).resolve().parent
RESOURCES = {
    'openpi.tar.gz': (
        'https://codeload.github.com/bitqjy/openpi/tar.gz/6f5e1f7922563a83f32947e57875bdaf0330a47e',
        'b2f9531e148f101280241789ef16bc9ca509c54b880958db1bee97882876922b'),
    'lerobot.tar.gz': (
        'https://codeload.github.com/huggingface/lerobot/tar.gz/0cf864870cf29f4738d3ade893e6fd13fbd7cdb5',
        '2455b2ed303778f8bcd570caceae0b22c97908eaaf029dff868d9f237b495c00'),
    'tokenizer.model': (
        'https://storage.googleapis.com/big_vision/paligemma_tokenizer.model',
        '8986bb4f423f07f8c7f70d0dbe3526fb2316056c17bae71b1ea975e77a168fc6'),
}


def valid(path, digest, size=None):
    if not path.is_file() or (size is not None and path.stat().st_size != size):
        return False
    checksum = hashlib.sha256() if len(digest) == 64 else hashlib.sha1(f'blob {size}\0'.encode())
    with path.open('rb') as stream:
        for block in iter(lambda: stream.read(4 << 20), b''):
            checksum.update(block)
    return checksum.hexdigest() == digest


def fetch(item):
    path, url, digest, size = item
    if valid(path, digest, size):
        return
    path.parent.mkdir(parents=True, exist_ok=True)
    partial = path.with_name(path.name + '.part')
    if valid(partial, digest, size):
        partial.replace(path)
        return
    print('Downloading', path, flush=True)
    args = ['curl', '-q', '-fsSL', '--proto', '=https', '--retry', '3', '--connect-timeout', '20',
            '--speed-limit', '1024', '--speed-time', '90', '--max-time', '3600']
    block = 32 << 20
    if size and size > block:
        # Large single HTTP streams often stall. Keep completed ranges across retries.
        start = partial.stat().st_size if partial.exists() else 0
        if start >= size:
            raise ValueError(f'Corrupt download: move {partial} aside and retry')

        def download(offset):
            end = min(offset + block, size) - 1
            part = partial.with_suffix(f'.range-{offset}')
            if not part.exists() or part.stat().st_size != end - offset + 1:
                subprocess.run([*args, '--max-filesize', str(end - offset + 1), '-r', f'{offset}-{end}', '-o', str(part), url], check=True)
            if part.stat().st_size != end - offset + 1:
                raise ValueError(f'Invalid HTTP range: {part}')
            return part

        with ThreadPoolExecutor(max_workers=3) as pool, partial.open('ab') as out:
            for part in pool.map(download, range(start, size, block)):
                with part.open('rb') as src:
                    shutil.copyfileobj(src, out, 1 << 20)
                out.flush()
                part.unlink()
    else:
        subprocess.run([*args, '-o', str(partial), url], check=True)
    if not valid(partial, digest, size):
        raise ValueError(f'Checksum mismatch for {path}, refusing to load')
    partial.replace(path)


def weights(step, endpoint):
    revision, *lines = (HERE / 'weights.txt').read_text().splitlines()
    base = f"{endpoint.rstrip('/')}/qjybit/pi05-kitchen-bci-v4/resolve/{revision.removeprefix('# ')}"
    for line in lines:
        name, size, checksum = line.split()
        if name.startswith(step + '/'):
            yield Path('weights') / name, f'{base}/{name}', checksum, int(size)


if __name__ == '__main__':
    parser = argparse.ArgumentParser()
    parser.add_argument('component', choices=['sources', '21999', '15000'])
    parser.add_argument('--endpoint', default='https://huggingface.co')
    args = parser.parse_args()
    if args.component == 'sources':
        items = [(Path('incoming') / name, url, digest, None) for name, (url, digest) in RESOURCES.items()]
    else:
        items = list(weights(args.component, args.endpoint))
        if len(items) != 19:
            raise ValueError('Incomplete weight manifest')
    with ThreadPoolExecutor(max_workers=4) as pool:
        list(pool.map(fetch, items))
    print(f'Validated {len(items)} files ({args.component})')
