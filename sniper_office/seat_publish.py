"""Publishes what the sandbox user may read: this package, optionally a project's git-tracked tree, and a Python runtime. Nothing under /home is reachable from that user."""
from contextlib import contextmanager
import hashlib
import os
from pathlib import Path

from . import seat_sandbox as B
from .services import publish_hooks
import re
import shutil
import stat
import subprocess
import sys
import sysconfig
import tarfile
import tempfile
import urllib.request

FORBIDDEN=re.compile(r'(^|/)(\.env(\..*)?|.*keypair.*|.*\.(key|pem|p12|pfx)|\.credentials\.json|credentials\.json|runtime\.json|.*\.db(-wal|-shm)?)$',re.I)
# certifi's public CA bundle is the only .pem allowed: it holds no private key.
# litellm's bundled public key (a PUBLIC KEY block, no private key); only this exact path. _has_key still reads its contents.
ALLOWED=re.compile(r'(^|/)(\.env\.example|certifi/cacert\.pem|.*/test[^/]*\.pem)$|^lib/python3\.13/site-packages/litellm/proxy/auth/public_key\.pem$')
# Header plus key body: source that only names the marker (log redaction, this file) is not a key.
PRIVATE=re.compile(rb'-----BEGIN [A-Z ]*PRIVATE KEY-----\s+[A-Za-z0-9+/]{32}')
# Latest at 2026-10-30. A new SDK resets usage scope, so a bump restarts calibration: move these with the seat configs' sdk_version.
# Browser packages share the Playwright 1.64 protocol/browser line.  Keep the
# fork and the upstream client aligned; crawl4ai imports both clients.
SEAT_PINS={'claude-agent-sdk':'0.2.189','playwright':'1.65.2','playwright-stealth':'2.0.3','patchright':'1.64.4','crawl4ai':'0.9.6'}
SEAT_CLI_SHA256='a2df1f41bb00250992926420d0063f89b127cb81abdd284dbefb80c50ff1d026'   # the CLI 2.1.332 in that wheel
NODE_VERSION='24.13.0'
NODE_SHA256='e798599612f4bb71333a3397ab0d095fd62214e115aea45aa858a145fc72d67e'


def _verify_browser_runtime(env, browsers, node_root=None):
    """Check the staged clients and Chromium, not merely pip resolution."""
    code = """
import asyncio
import crawl4ai, patchright, playwright, playwright_stealth
from patchright.async_api import async_playwright as patchright_playwright
from playwright.async_api import async_playwright

async def check():
    async with async_playwright() as upstream:
        browser = await upstream.chromium.launch(headless=True)
        await browser.close()
    async with patchright_playwright() as fork:
        browser = await fork.chromium.launch(headless=True)
        await browser.close()

asyncio.run(check())
"""
    subprocess.run([sys.executable,'-c',code],check=True,capture_output=True,timeout=120,env=env)
    # Chromium only: the first executable under browsers/ is often ffmpeg, which cannot launch a browser.
    executables=[p for p in Path(browsers).rglob('*') if p.is_file() and os.access(p,os.X_OK) and p.name in ('chrome-headless-shell','chrome')]
    if not executables:
        raise ValueError('publish_chromium_missing')
    if node_root is not None:
        node=node_root/'bin/node';puppeteer=node_root/'node_modules/puppeteer-core'
        js="""const p=require('puppeteer-core'); (async()=>{const b=await p.launch({headless:true,executablePath:process.env.OFFICE_CHROMIUM,args:['--no-sandbox']});await b.close()})().catch(e=>{console.error(e);process.exit(1)})"""
        node_env=dict(env,OFFICE_CHROMIUM=str(executables[0]),NODE_PATH=str(node_root/'node_modules'))
        subprocess.run([str(node),'-e',js],check=True,capture_output=True,timeout=120,env=node_env,cwd=str(node_root))


def _stage_node_runtime(root, package_root):
    """Stage a checksum-pinned Node distribution and install only package-lock dependencies."""
    archive=Path(tempfile.mkstemp(prefix='office-node-',suffix='.tar.xz')[1])
    try:
        urllib.request.urlretrieve('https://nodejs.org/dist/v%s/node-v%s-linux-x64.tar.xz'%(NODE_VERSION,NODE_VERSION),archive)
        if hashlib.sha256(archive.read_bytes()).hexdigest()!=NODE_SHA256:raise ValueError('publish_node_hash')
        unpack=Path(tempfile.mkdtemp(prefix='office-node-unpack-'))
        with tarfile.open(archive,'r:xz') as tar:tar.extractall(unpack,filter='data')
        source=unpack/('node-v%s-linux-x64'%NODE_VERSION)
        node=root/'node';shutil.copytree(source,node)
        for name in ('package.json','package-lock.json'):shutil.copy2(Path(package_root)/name,node/name)
        subprocess.run(['npm','ci','--ignore-scripts','--omit=dev','--prefix',str(node)],check=True,capture_output=True,timeout=600)
    finally:
        archive.unlink(missing_ok=True)


def _has_key(path):
    """Streams every file, however large. The overlap keeps a key split across two chunks visible."""
    tail=b''
    with open(path,'rb') as f:
        for part in iter(lambda:f.read(1024**2),b''):
            # Keep a header across arbitrarily long whitespace without retaining that padding.
            data=re.sub(rb'\s+',b' ',tail+part)
            if PRIVATE.search(data):return True
            tail=data[-256:]
    return False


SEAT_UNITS=['office-seat@*']   # host units that import the release; a project appends its own before publishing


def seats_running():
    """An idle seat host runs no sandbox under the sandbox user, so its unit counts too. Every seat model process lives under a --die-with-parent bwrap; the uid's idle desktop services (pipewire, dbus) do not. A failed read counts as running."""
    try:
        out=subprocess.run(['ps','-u',B.USER,'-o','comm='],capture_output=True,text=True,timeout=10,check=True).stdout
        units=subprocess.run(['systemctl','--user','list-units','--no-legend','--plain','--state=active,activating,reloading,deactivating',*SEAT_UNITS],capture_output=True,text=True,timeout=10,check=True).stdout
    except (OSError,subprocess.SubprocessError):return True
    return 'bwrap' in out.split() or bool(units.strip())


def _forbidden_name(rel):
    return FORBIDDEN.search(rel) and not ALLOWED.search(rel)


def refused(root):
    """Paths that must never be published: names on the list, private key text, or anything but plain files and dirs."""
    bad=[]
    root=Path(root)
    for path in root.rglob('*'):
        rel=path.relative_to(root).as_posix();mode=path.lstat().st_mode
        if _forbidden_name(rel):bad.append(rel+':name');continue
        if stat.S_ISLNK(mode):
            try:target=path.resolve()
            except (OSError,RuntimeError):bad.append(rel+':symlink_unreadable');continue
            if not target.is_relative_to(root.resolve()):bad.append(rel+':symlink_out')
            continue
        if not (stat.S_ISREG(mode) or stat.S_ISDIR(mode)):bad.append(rel+':type');continue
        if stat.S_ISREG(mode) and _has_key(path):bad.append(rel+':private_key')
    return bad


def _require_publishable(root):
    bad=refused(root)
    if bad:raise ValueError('publish_refused:'+','.join(sorted(bad)[:8]))


def _swap(new,dest):
    """A bind mount pins the old directory, not its files, so deleting the old tree would break a running seat. Callers refuse while one runs."""
    try:_require_publishable(new)
    except ValueError:
        shutil.rmtree(new);raise
    # copytree's copystat drops setgid, so groups vary and the host user cannot chgrp to the sandbox user. The 2750 bridge dir is the gate; nothing inside is secret.
    subprocess.run(['chmod','-R','go+rX,go-w',str(new)],check=True)
    old=Path(str(dest)+'.old')
    if dest.exists():dest.rename(old)
    new.rename(dest)
    if old.exists():shutil.rmtree(old)


@contextmanager
def _checked_package(repo,sha,running,options):
    if repo is not None and not re.fullmatch(r'[0-9a-f]{40}',str(sha)):raise ValueError('publish_sha')
    if running():raise ValueError('publish_seats_running')
    with tempfile.TemporaryDirectory(prefix='office-release-check-') as scratch:
        package=Path(scratch)/'sniper_office'
        source=Path(__file__).resolve().parent

        def ignore(directory,names):
            relative=Path(directory).relative_to(source)
            for name in names:
                rel=(relative/name).as_posix()
                if _forbidden_name(rel):raise ValueError('publish_refused:'+rel+':name')
            return {'__pycache__'}

        shutil.copytree(source,package,symlinks=True,ignore=ignore)
        _require_publishable(package)
        publish_hooks.check(repo,sha,package,**options)
        yield package


def _publish_checked_release(repo,sha,bridge,package):
    bridge=Path(bridge);new=bridge/('release.new')
    if new.exists():shutil.rmtree(new)
    new.mkdir()
    try:
        if repo is not None:
            with tempfile.TemporaryFile() as raw:
                subprocess.run(['git','-C',str(repo),'archive','--format=tar',sha],stdout=raw,check=True)
                raw.seek(0)
                with tarfile.open(fileobj=raw) as tar:tar.extractall(new,filter='data')
            (new/'.env.example').unlink(missing_ok=True)
            (new/'PUBLISHED_SHA').write_text(sha+'\n')
        # The sandbox children run the checked package, which replaces any copy in the tracked tree.
        destination=new/'sniper_office'
        if destination.is_symlink():raise ValueError('publish_refused:sniper_office:symlink')
        if destination.exists():shutil.rmtree(destination)
        shutil.move(package,destination)
        _swap(new,bridge/'release')
    finally:
        if new.exists():shutil.rmtree(new)


def publish_release(repo,sha,bridge,*,running=seats_running,**options):
    """Publish this package and the optional project's git-tracked files at a full SHA."""
    with _checked_package(repo,sha,running,options) as package:
        _publish_checked_release(repo,sha,bridge,package)


def stale_pins():
    """Operator order 2026-10-30: seats stay on the latest tooling. Returns what is behind; a failed lookup is reported, not read as current."""
    behind={}
    for name,pinned in SEAT_PINS.items():
        try:
            out=subprocess.run([sys.executable,'-m','pip','index','versions',name],capture_output=True,text=True,timeout=60).stdout
            latest=re.match(r'\S+ \(([^)]+)\)',out).group(1)
        except (OSError,subprocess.SubprocessError,AttributeError):latest='unknown'
        if latest!=pinned:behind[name]=dict(pinned=pinned,latest=latest)
    return behind


def publish_runtime(bridge,*,running=seats_running):
    """Interpreter, stdlib, the pinned seat packages and their browser. Nothing else comes along. Not v1's vendored SDK: v1 keeps its own pin for rollback."""
    if running():raise ValueError('publish_seats_running')
    bridge=Path(bridge);new=bridge/'runtime.new';prefix=Path(sys.base_prefix)
    if new.exists():shutil.rmtree(new)
    version='python%d.%d'%sys.version_info[:2]
    (new/'bin').mkdir(parents=True);(new/'lib').mkdir()
    shutil.copy2(prefix/'bin'/version,new/'bin'/version);(new/'bin/python3').symlink_to(version)
    soname=sysconfig.get_config_var('INSTSONAME')
    shutil.copy2(prefix/'lib'/soname,new/'lib'/soname)
    site=new/'lib'/version/'site-packages'
    shutil.copytree(prefix/'lib'/version,new/'lib'/version,ignore=shutil.ignore_patterns('site-packages','__pycache__','test'))
    site.mkdir()
    try:
        subprocess.run([sys.executable,'-m','pip','install','--quiet','--no-input','--target',str(site),*['%s==%s'%kv for kv in SEAT_PINS.items()]],check=True,capture_output=True,timeout=600)
        cli=site/'claude_agent_sdk/_bundled/claude'
        if hashlib.sha256(cli.read_bytes()).hexdigest()!=SEAT_CLI_SHA256:raise ValueError('publish_cli_hash')
        env=dict(os.environ,PYTHONPATH=str(site),PLAYWRIGHT_BROWSERS_PATH=str(new/'browsers'))
        subprocess.run([sys.executable,'-m','playwright','install','chromium-headless-shell'],check=True,capture_output=True,timeout=600,env=env)
        # Patchright pins its own Chromium revision; the Playwright install above does not provide it.
        subprocess.run([sys.executable,'-m','patchright','install','chromium-headless-shell'],check=True,capture_output=True,timeout=600,env=env)
        _stage_node_runtime(new,Path(__file__).resolve().parents[1])
        _verify_browser_runtime(env,new/'browsers',new/'node')
    except (OSError,subprocess.SubprocessError,ValueError):
        shutil.rmtree(new);raise
    _swap(new,bridge/'runtime')


def main(argv=None):
    import argparse
    parser=argparse.ArgumentParser()
    parser.add_argument('--repo');parser.add_argument('--sha');parser.add_argument('--bridge',default=str(B.BRIDGE))
    publish_hooks.add_arguments(parser)
    options=vars(parser.parse_args(argv))
    repo,sha,bridge=(options.pop(name) for name in ('repo','sha','bridge'))
    behind=stale_pins()
    if behind:print('publish_pins_not_latest',behind)
    from sniper_office.seat_host import lifecycle
    with lifecycle(bridge):   # the lock a wake holds for its whole run
        with _checked_package(repo,sha,seats_running,options) as package:
            publish_runtime(bridge)
            _publish_checked_release(repo,sha,bridge,package)


if __name__=='__main__':
    main()
