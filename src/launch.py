import os, sys, subprocess, tempfile, pathlib, time, uuid, json, re
root=pathlib.Path(__file__).resolve().parent
PS=pathlib.Path(os.environ['SystemRoot'])/'System32/WindowsPowerShell/v1.0/powershell.exe'

def reserve_launch(name=r'Local\CodexRelaySwitcher.Launch.2p2nqsd0c76g0'):
    # Keep a session-local handle until the launcher exits after the handshake.
    import ctypes as ct, atexit
    kernel=ct.WinDLL('kernel32',use_last_error=True)
    kernel.CreateMutexW.restype=ct.c_void_p
    ct.set_last_error(0)
    handle=kernel.CreateMutexW(None,False,name)
    err=ct.get_last_error()
    if not handle:raise ct.WinError(err)
    if err==183:
        kernel.CloseHandle(ct.c_void_p(handle))
        return False
    atexit.register(kernel.CloseHandle,ct.c_void_p(handle))
    return True

def processes():
    # Return only role flags and ancestry. Never capture raw arguments in Python.
    script=r"""
$ErrorActionPreference='Stop'
[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false)
$sid=[Diagnostics.Process]::GetCurrentProcess().SessionId
$rows=@(Get-CimInstance Win32_Process -Filter "SessionId=$sid AND (Name='ChatGPT.exe' OR Name='PickerHost.exe' OR Name='python.exe' OR Name='pythonw.exe')" |
 Where-Object { $_.Name -in 'ChatGPT.exe','PickerHost.exe' -or $_.CommandLine -match '[\\/]picker\.py"?(?:\s|$)' } |
 ForEach-Object {
  [pscustomobject]@{
    id=[int]$_.ProcessId
    parent=[int]$_.ParentProcessId
    started=$_.CreationDate.ToFileTimeUtc()
    name=$_.Name
    path=$_.ExecutablePath
    known=[bool]$_.CommandLine
    child=($_.CommandLine -match '(?:^|\s)"?--type(?:=|\s)')
    update=($_.CommandLine -match '(?:^|\s)"?--codex-update-attempt(?:=|\s)')
    server=($_.CommandLine -match '(?:^|\s)"?app-server"?(?:\s|$)')
  }
 })
ConvertTo-Json -Compress -InputObject $rows
"""
    raw=subprocess.check_output([PS,'-NoProfile','-NonInteractive','-Command',script],
        encoding='utf-8-sig',timeout=12,stderr=subprocess.DEVNULL)
    rows=json.loads(raw)
    if not isinstance(rows,list):raise ValueError('process inventory')
    return rows

def blockers(rows,app,host):
    family=r'OpenAI\.Codex_[0-9.]+_[^\\]+__2p2nqsd0c76g0\\app\\ChatGPT\.exe$'
    by_id={row['id']:row for row in rows}
    workers={row['parent'] for row in rows if row['name'].lower() in ('python.exe','pythonw.exe')
             and row['server'] and row['parent'] in by_id and by_id[row['parent']]['started']<=row['started']}
    existing={}
    for row in rows:
        if row['name'].lower()!='chatgpt.exe':continue
        if not row['path'] or not row['known']:
            existing[row['id']]='无法确认身份的桌面进程'
            continue
        path=pathlib.Path(row['path'])
        if not row['child'] and (path==app or re.search(family,str(path),re.I)):
            existing[row['id']]='更新后启动的 Codex' if row['update'] else 'Codex 桌面'
    for row in rows:
        # Tool-side auth helpers forward app-server directly to codex.exe.
        if (row['id'] not in workers or not row['server'] or not row['path']
                or pathlib.Path(row['path'])!=host):continue
        parent=row
        owner=None
        for _ in range(8):
            ancestor=by_id.get(parent['parent'])
            if not ancestor or ancestor['started']>parent['started']:break
            if ancestor['id'] in existing:
                owner=ancestor['id']
                break
            parent=ancestor
        if owner is not None:
            existing[owner]='已接入选择器的 Codex'
        else:
            existing[row['id']]='独立运行的选择器后端'
    return existing

def check_instances(app,host,inspect_only=False):
    try:
        found=blockers(processes(),app,host)
    except (OSError,subprocess.SubprocessError,ValueError,TypeError,KeyError):
        sys.exit('未能核对已有实例，已取消本次启动。现有进程保持运行。')
    if found:
        print('检测到 '+ '、'.join(f'{name}（PID {pid}）' for pid,name in found.items()),flush=True)
        if not inspect_only:
            sys.exit('已取消重复启动。请从任务栏或托盘打开现有窗口。若要换入口，等工作完成后再完全退出原应用。')
    elif inspect_only:print('当前 Windows 会话未发现重复实例。',flush=True)
    if inspect_only:sys.exit(0)

def candidates():
    try:
        locations = subprocess.check_output([
            PS, '-NoProfile', '-NonInteractive', '-Command',
            '[Console]::OutputEncoding=[Text.UTF8Encoding]::new($false); '
            'Get-AppxPackage -Name OpenAI.Codex | Select-Object -ExpandProperty InstallLocation'
        ], encoding='utf-8-sig', timeout=15, stderr=subprocess.DEVNULL)
        for location in locations.splitlines():
            if pathlib.Path(location.strip()).is_absolute():
                yield pathlib.Path(location.strip())/'app/resources/codex.exe'
    except (OSError, subprocess.SubprocessError, UnicodeError):
        pass

def checked_alias(name, entry, target):
    """Use only Windows AppExecLinks for the same registered Codex installation."""
    import ctypes as ct
    alias=pathlib.Path(os.environ['LOCALAPPDATA'])/'Microsoft/WindowsApps'/name
    kernel=ct.WinDLL('kernel32',use_last_error=True)
    kernel.CreateFileW.restype=ct.c_void_p
    handle=ct.c_void_p(kernel.CreateFileW(str(alias),0,7,None,3,0x00200000,None))
    if handle.value==ct.c_void_p(-1).value:raise ct.WinError(ct.get_last_error())
    try:
        buf=ct.create_string_buffer(16384)
        size=ct.c_ulong()
        if not kernel.DeviceIoControl(handle,0x900a8,None,0,buf,len(buf),ct.byref(size),None):
            raise ct.WinError(ct.get_last_error())
        raw=buf.raw[:size.value]
        if int.from_bytes(raw[:4],'little')!=0x8000001B:raise ValueError(name)
        fields=raw[12:].decode('utf-16-le').split('\0')
        family='OpenAI.Codex_2p2nqsd0c76g0'
        if (len(fields)<3 or fields[:2]!=[family,family+'!'+entry]
                or pathlib.Path(fields[2])!=target or not target.is_file()):
            raise ValueError(name)
        return alias
    finally:
        kernel.CloseHandle(handle)

def installed():
    cli = next((p for p in candidates() if p.is_file()
                and (p.parent/'webview.asar').is_file()
                and (p.parent.parent/'ChatGPT.exe').is_file()), None)
    if cli is None:
        raise ValueError('Install the Windows Store version of Codex first.')
    app = cli.parents[1]/'ChatGPT.exe'
    entry = checked_alias('chatgpt-desktop.exe', 'App', app)
    return cli, app, entry


def environment(data, cli, host, enable_review=False, archive_recovery=False):
    env = dict(os.environ)
    # Scope the override to this child, even when invoked from a Codex terminal.
    for name in list(env):
        if name.upper().startswith(('PICKER_', 'CRS_')) or name.upper() in {
                'CODEX_HOME','CODEX_CLI_PATH','CODEX_ELECTRON_USER_DATA_PATH',
                'OPENAI_API_KEY','OPENAI_BASE_URL','CODEX_API_KEY','CHATGPT_BASE_URL'}:
            del env[name]
    env.update(CRS_PYTHON=sys.executable, CRS_REAL_CLI=str(cli), CRS_DATA=str(data),
               CRS_RUN_ID=uuid.uuid4().hex, CRS_REVIEW='1' if enable_review else '0',
               CRS_ARCHIVE_RECOVERY='1' if archive_recovery else '0',
               CODEX_HOME=str(data/'home'), CODEX_CLI_PATH=str(host),
               CODEX_ELECTRON_USER_DATA_PATH=str(data/'desktop'))
    return env


def desktop_command(entry, env):
    # Chromium takes its profile lock before the desktop reads Electron overrides.
    return [entry, '--user-data-dir=' + env['CODEX_ELECTRON_USER_DATA_PATH']]


def main():
    import argparse
    sys.path.insert(0,str(root))
    import vault
    parser=argparse.ArgumentParser(description='Codex Relay Switcher for Windows')
    group=parser.add_mutually_exclusive_group(required=True)
    group.add_argument('--setup', action='store_true', help='configure a private profile')
    group.add_argument('--check', action='store_true', help='verify without starting Desktop')
    group.add_argument('--start', action='store_true', help='launch the dedicated profile')
    parser.add_argument('--relay-review',action='store_true',
                        help='allow the relay to receive and assess auto-review requests for relay chats')
    parser.add_argument('--archive-recovery',action='store_true',
                        help='permit a temporary archive/restore after relay failure and manual OpenAI selection')
    args=parser.parse_args()
    if (args.relay_review or args.archive_recovery) and not args.start:
        parser.error('Optional recovery and review flags require --start')
    if sys.platform!='win32' or sys.version_info<(3,11):
        raise ValueError('Requires Windows and Python 3.11+')
    data=vault.data_dir()
    vault.ensure_layout(data)
    host=root/'PickerHost.exe'
    if args.setup:
        vault.configure(data)
        return
    cli,app,entry=installed()
    if not host.is_file():
        raise ValueError('Run build.cmd to compile PickerHost first')
    env=environment(data,cli,host,args.relay_review,args.archive_recovery)
    if args.check:
        with tempfile.TemporaryDirectory(dir=root) as tmp:
            result=subprocess.run([host,'--version'],env=dict(env,CODEX_HOME=tmp),
                                  stdout=subprocess.PIPE,timeout=15)
        if result.returncode or b'codex-cli ' not in result.stdout:
            raise ValueError('The bridge could not run the installed CLI')
        print('Windows package:',app.parents[1].name)
        print('Bridge:',result.stdout.decode('utf8').strip())
        if not (data/vault.FILENAME).exists():
            print('Not configured yet. Run setup.cmd.')
        else:
            profile=vault.load(data)
            print('Profile readable. Configured model IDs:',len(profile['models']))
        print('No desktop or relay request started.')
        return
    if not reserve_launch():sys.exit('Another launch is in progress.')
    check_instances(app,host)
    if not (data/vault.FILENAME).is_file():sys.exit('Run setup.cmd first.')
    profile=vault.load(data)
    print('Relay:',profile['label'],profile['base_url'],flush=True)
    if args.relay_review:
        print('WARNING: the selected relay receives approval context and returns decisions.',flush=True)
    if args.archive_recovery:
        print('Temporary archive/restore enabled for manual recovery of failed relay chats.',flush=True)
    if (data/'disabled.flag').exists():sys.exit('Profile disabled')
    (data/'home').mkdir(exist_ok=True)
    status=data/'handshake.txt'
    desktop=subprocess.Popen(desktop_command(entry,env),cwd=app.parent,env=env,stdin=-3,stdout=-3,stderr=-3)
    for _ in range(120):
        time.sleep(.25)
        try:
            if status.read_text('ascii')==env['CRS_RUN_ID']:
                print('Desktop backend connected. Check for Relay / labels in the model menu.')
                return
        except OSError:pass
        if desktop.poll() is not None:
            sys.exit(f'Desktop exited before the backend handshake (code {desktop.returncode}). Check for an existing instance or a locked profile.')
    sys.exit('No confirmed backend handshake. Check Desktop and fully exit it before trying again.')


if __name__=='__main__':
    try:main()
    except (OSError,ValueError,KeyError,subprocess.SubprocessError,EOFError) as e:
        message=str(e) if type(e) is ValueError else type(e).__name__
        sys.exit('Relay Switcher: '+message)
