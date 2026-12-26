"""Create a portable Linux SSH client + deployment kit and Unity viewer."""
import subprocess
import sys
import zipfile

from . import cloud


def main():
    target = cloud.ROOT / 'tmp/KitchenCloudV4-kit.zip'
    subprocess.run([sys.executable, '-B', '-m', 'scripts.pi05_v4.unity_assets'],
                   cwd=cloud.ROOT, check=True)
    with zipfile.ZipFile(target, 'w', compression=zipfile.ZIP_DEFLATED) as kit:
        for name in ['cloud.py', 'connect.py', 'README.md', 'WEB.md']:
            kit.write(cloud.HERE / name, name)
        kit.write(target.with_name('KitchenCloudV4-Unity.zip'), 'KitchenCloudV4-Unity.zip')
        kit.writestr('pi05-v4.sh', subprocess.check_output(['bash', cloud.HERE / 'pack.sh']))
        kit.writestr('sim.tar.xz', cloud.bundle())
    print(target)


if __name__ == '__main__':
    main()
