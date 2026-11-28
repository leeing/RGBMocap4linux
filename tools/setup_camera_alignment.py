"""Download pinned GeoCalib/Kornia support; no pip install or shared-package changes."""
from pathlib import Path
import json,os,platform,zipfile,stat,uuid,subprocess
from mocap.paths import ROOT
from mocap.storage import atomic_json
from mocap.camera_alignment_support import RECEIPT, RUNTIME, identity, base_identity, configuration

LINUX_KORNIA_RS = {
    'x86_64': {
        'url': 'https://files.pythonhosted.org/packages/e9/af/459207ad974d4b0540ff949d0fe2f6197eca905dc4db15b58a230ad5c902/kornia_rs-0.1.9-cp310-cp310-manylinux_2_17_x86_64.manylinux2014_x86_64.whl',
        'filename': 'kornia_rs-0.1.9-cp310-cp310-manylinux_2_17_x86_64.manylinux2014_x86_64.whl',
        'bytes': 2759368,
        'sha256': 'ba36918487a6c9f3b8914562fa94011b82fc4fa822b626763babaf3669aaece1',
    },
    'aarch64': {
        'url': 'https://files.pythonhosted.org/packages/e6/49/e8c3865c856c3e95d7b97d8070e14c685fc2eaea9d22787da3a94e6f6d35/kornia_rs-0.1.9-cp310-cp310-manylinux_2_17_aarch64.manylinux2014_aarch64.whl',
        'filename': 'kornia_rs-0.1.9-cp310-cp310-manylinux_2_17_aarch64.manylinux2014_aarch64.whl',
        'bytes': 2487276,
        'sha256': 'd545c3f323d37745228681a71b577e88468d54b965e2194c0e346bb0a969c5f3',
    },
}

def prepare(cache=None):
    from tools.support_components import download
    try:
        current=configuration();print('Keeping verified MAMMA camera alignment support.',flush=True);return current
    except (OSError,ValueError,KeyError,TypeError):pass
    source=identity()
    lock=json.loads((ROOT/'installer/camera-alignment.json').read_text('utf8'))
    if os.name != 'nt':
        arch = platform.machine().lower()
        arch_key = 'aarch64' if arch in ('aarch64', 'arm64') else 'x86_64'
        lock = dict(lock, sources=dict(lock['sources'], kornia_rs=LINUX_KORNIA_RS[arch_key]))
    base=base_identity()
    cache=Path(cache) if cache else ROOT/'.setup/camera-alignment-downloads';cache.mkdir(parents=True,exist_ok=True)
    folder=ROOT/RUNTIME/('alignment-'+source[:16]+'-'+uuid.uuid4().hex[:8])
    archives={}
    for name,row in lock['sources'].items():
        print('Preparing MAMMA camera alignment: '+name,flush=True)
        archives[name]=download(cache,name,row)
    folder.mkdir(parents=True)
    for name,archive in archives.items():
        with zipfile.ZipFile(archive) as z:
            for info in z.infolist():
                p=Path(info.filename)
                if p.is_absolute() or '..' in p.parts or '\\' in info.filename or ':' in info.filename or stat.S_ISLNK(info.external_attr>>16):raise ValueError('Unsafe alignment archive')
                if info.file_size>128*1024**2:raise ValueError('Alignment support file too large')
                if info.is_dir() or '__pycache__' in p.parts or p.suffix in ('.pyc','.pyo'):continue
                if name=='geocalib':
                    p=Path(*p.parts[1:])
                    if not p.parts or (p.parts[0]!='geocalib' and p.name not in ('LICENSE','NOTICE','LICENSE-WEIGHTS')):continue
                    if p.name in ('LICENSE','NOTICE','LICENSE-WEIGHTS'):p=Path('licenses/geocalib')/p
                target=folder/p;target.parent.mkdir(parents=True,exist_ok=True);target.write_bytes(z.read(info))
    from mocap.platform_paths import runtime_python
    rt_py=runtime_python(ROOT/'runtime')
    env=os.environ.copy()
    if os.name!='nt' and Path('/dev/dxg').exists() and Path('/usr/lib/wsl/lib').is_dir():
        parts=[p for p in env.get('LD_LIBRARY_PATH','').split(':') if p]
        if '/usr/lib/wsl/lib' not in parts:env['LD_LIBRARY_PATH']=':'.join(['/usr/lib/wsl/lib',*parts])
    code='import sys;sys.path.insert(0,'+repr(str(ROOT))+');from mocap.runtime_registry import activate;activate('+repr(str(ROOT))+',"flow");sys.path.insert(0,'+repr(str(folder))+');import torch,kornia,kornia_rs;from geocalib import GeoCalib;assert kornia.__version__=="0.7.4";assert torch.cuda.is_available();print("MAMMA camera alignment imports verified")'
    subprocess.run([str(rt_py),'-I','-X','utf8','-B','-c',code],env=env,check=True,timeout=180)
    if base_identity()!=base:raise RuntimeError('Camera alignment base runtime changed during setup; retry install.cmd.')
    if identity()!=source:raise RuntimeError('Camera alignment setup files changed during setup; retry install.cmd.')
    atomic_json(folder/'PROVENANCE.json',lock)
    files={p.relative_to(folder).as_posix():[p.stat().st_size,p.stat().st_mtime_ns] for p in folder.rglob('*') if p.is_file()}
    atomic_json(ROOT/RECEIPT,dict(identity=source,base_identity=base,folder=folder.relative_to(ROOT).as_posix(),files=files))
    print('MAMMA camera alignment support ready; model weights remain separate.',flush=True);return folder
