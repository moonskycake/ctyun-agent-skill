# ============================================================================
#  Pi clipboard RPC agent  v4  --  runs INSIDE the cloud desktop
#  transport : SPICE clipboard (vdagent). No network traffic at all.
#
#  req : #PI#req#<id>#<tmo>#<b64len>#<sig32>#<b64>#END   sig = HMAC-SHA256(PSK,"q|id|tmo|len|b64")[:32]
#  res : #PI#res#<id>#<b64len>#<sig32>#<b64>#END         sig = HMAC-SHA256(PSK,"s|id|len|b64")[:32]
#
#  verbs : <powershell> | PING | STOP | PI_HELLO | PI_SLICE <epoch> <off> <len>
#          PASTE#<b64json> | KEY#<b64json> | FRONT#grant#<b64json>
#          FRONT#focus#<b64json> | RELEASE#<ticket> | WORKER#<b64json>
#
#  request binding (v4.1): every payload that can have a side effect starts
#  with      PI_META <b64(json)>
#            json = {v:2, inst, host, user}   <- the host's cached hello
#  The agent compares it with its own identity BEFORE running anything and
#  refuses a mismatch (E_PEER_UNBOUND / E_INSTANCE_CHANGED / E_HOST_CHANGED /
#  E_USER_CHANGED); nothing is executed in that case.  PI_HELLO, PING and
#  PI_SLICE are the only unbound verbs.  A v3 agent simply sees an unknown
#  first line; the explicit legacy-bootstrap upgrade path is the one way a
#  host may still send an unbound payload.
#
#  every payload answer carries a structured trailer (see wire.py):
#      <body>[PI:ENV]<b64(json)>#END#
#      json = {v:2, ok, kind, err, meta, total}
#  PING/STOP/PI_SLICE answers stay raw (they are protocol, not payloads).
#
#  v4 changes (2011 review):
#   - hello/instance/caps handshake; capabilities are advertised, never assumed
#   - input verbs verify hwnd+pid+process start BEFORE touching the clipboard,
#     and report injected events instead of claiming the app accepted the text
#   - foreground takeover requires a host ticket that carries a real user
#     approval record; tickets are bounded, revocable, instance-bound
#   - duplicate request ids replay the cached frame (keyed by request digest)
#     instead of re-executing; a reused id with a different body is refused
#   - abandoned runspaces are reaped without blocking and capped in number
#   - WORKER runs a one-shot child process (own Process handle, plus a Job
#     Object so descendants die too) that can be killed on timeout; PS5 child
#     defaults to STA, so the UIA/COM path asks for -Mta explicitly
#   - the orphan monitor is independent of the request watchdog: count + oldest
#     age, never reset by a later request's Tick/Idle
#   - the result cache stores the request digest (payload + tmo): a replay must
#     be the same request, a reused id with a different body is refused
# ============================================================================
$PSK = $env:PI_PSK
if (-not $PSK -or $PSK -cnotmatch '\A[0-9a-fA-F]{64}\z') {
    Write-Error 'A configured 64-hex PI_PSK is required. Use Start-Agent.cmd.'
    exit 2
}
# Keep the key in this process only; do not pass it on to workers.
Remove-Item Env:PI_PSK -ErrorAction SilentlyContinue

Add-Type -AssemblyName System.Windows.Forms
Add-Type -AssemblyName System.Drawing
Add-Type -Namespace Win32 -Name Native -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern uint GetClipboardSequenceNumber();
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool SetProcessDPIAware();
'@
Add-Type -Namespace PIW -Name U -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern System.IntPtr GetForegroundWindow();
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool SetForegroundWindow(System.IntPtr h);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool AttachThreadInput(uint a, uint b, bool f);
[System.Runtime.InteropServices.DllImport("kernel32.dll")] public static extern uint GetCurrentThreadId();
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern uint GetWindowThreadProcessId(System.IntPtr h, out uint pid);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern uint SendInput(uint n, INPUT[] i, int cb);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool IsWindow(System.IntPtr h);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern void SwitchToThisWindow(System.IntPtr h, bool alt);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool ShowWindow(System.IntPtr h, int c);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool IsWindowVisible(System.IntPtr h);
[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Explicit, Size = 40)]
public struct INPUT {
  [System.Runtime.InteropServices.FieldOffset(0)]  public uint type;
  [System.Runtime.InteropServices.FieldOffset(8)]  public ushort wVk;
  [System.Runtime.InteropServices.FieldOffset(10)] public ushort wScan;
  [System.Runtime.InteropServices.FieldOffset(12)] public uint dwFlags;
  [System.Runtime.InteropServices.FieldOffset(16)] public uint time;
  [System.Runtime.InteropServices.FieldOffset(24)] public System.IntPtr dwExtraInfo;
}
public static int StructSize() { return System.Runtime.InteropServices.Marshal.SizeOf(typeof(INPUT)); }
static INPUT Ev(ushort vk, ushort scan, uint flags) {
  var i = new INPUT(); i.type = 1; i.wVk = vk; i.wScan = scan; i.dwFlags = flags; return i;
}
public static uint Combo(ushort mod, ushort modScan, ushort vk, ushort scan) {
  var a = new INPUT[4];
  a[0] = Ev(mod, modScan, 0);
  a[1] = Ev(vk, scan, 0);
  a[2] = Ev(vk, scan, 2);
  a[3] = Ev(mod, modScan, 2);
  return SendInput(4, a, System.Runtime.InteropServices.Marshal.SizeOf(typeof(INPUT)));
}
public static bool Focus(System.IntPtr h) {
  if (GetForegroundWindow() == h) return true;
  SwitchToThisWindow(h, true);
  System.Threading.Thread.Sleep(250);
  if (GetForegroundWindow() == h) return true;
  ShowWindow(h, 6); System.Threading.Thread.Sleep(150);
  ShowWindow(h, 9); System.Threading.Thread.Sleep(200);
  SetForegroundWindow(h); System.Threading.Thread.Sleep(200);
  return GetForegroundWindow() == h;
}
public static uint KeyDown(ushort vk, ushort scan) { var i = Ev(vk, scan, 0); return SendInput(1, new INPUT[]{ i }, System.Runtime.InteropServices.Marshal.SizeOf(typeof(INPUT))); }
public static uint KeyUp(ushort vk, ushort scan)   { var i = Ev(vk, scan, 2); return SendInput(1, new INPUT[]{ i }, System.Runtime.InteropServices.Marshal.SizeOf(typeof(INPUT))); }
'@
Add-Type -Namespace PI -Name Single -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
public static extern System.IntPtr CreateMutexW(System.IntPtr a, bool own, string name);
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
public static extern uint GetLastError();
public static System.IntPtr H;
public static bool Acquire() {
  H = CreateMutexW(System.IntPtr.Zero, true, "Local" + (char)92 + "pi-clipboard-agent");
  return H != System.IntPtr.Zero && GetLastError() != 183;
}
'@
Add-Type -Namespace PI -Name Watchdog -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll")] static extern void ExitProcess(uint uExitCode);
public static System.Threading.Timer T;
public static System.Diagnostics.Stopwatch SW = new System.Diagnostics.Stopwatch();
public static int LimitMs = 180000;
public static int OrphanCount = 0;
public static long OrphanOldestMs = 0;
public static int OrphanLimit = 4;
public static int OrphanBlockMs = 180000;
public static void Start() {
    T = new System.Threading.Timer(_ => {
        try {
            if (SW.IsRunning && SW.ElapsedMilliseconds > LimitMs) ExitProcess(42);
            if (OrphanCount >= OrphanLimit && OrphanOldestMs > OrphanBlockMs) ExitProcess(43);
        } catch {}
    }, null, 15000, 5000);
}
public static void Tick(int limitMs) { LimitMs = limitMs; SW.Restart(); }
public static void Idle() { SW.Reset(); }
public static void Orphans(int count, long oldestMs) { OrphanCount = count; OrphanOldestMs = oldestMs; }
'@
Add-Type -Namespace PIJ -Name Job -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
static extern System.IntPtr CreateJobObject(System.IntPtr a, string name);
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
static extern bool AssignProcessToJobObject(System.IntPtr job, System.IntPtr proc);
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
static extern bool TerminateJobObject(System.IntPtr job, uint code);
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
static extern bool CloseHandle(System.IntPtr h);
public static System.IntPtr Create() { return CreateJobObject(System.IntPtr.Zero, null); }
public static bool Add(System.IntPtr job, System.IntPtr proc) { return AssignProcessToJobObject(job, proc); }
public static bool Kill(System.IntPtr job, uint code) { return TerminateJobObject(job, code); }
public static void Close(System.IntPtr job) { CloseHandle(job); }
'@
[void][Win32.Native]::SetProcessDPIAware()

$MaxOut      = 100000
$MaxKeep     = 4000000
$MaxOrphans  = 4
$MaxOrphanAge = 240        # an abandoned runspace older than this is written off
# After Ctrl+V the guest keeps *our* text in the slot for this long so a slow
# target can still read it.  This is NOT a completion proof: an application may
# never consume the clipboard, and nothing here submits or verifies the text.
$PasteRetentionMs = 900
if ($env:PI_PASTE_RETENTION_MS) {
    [void][int]::TryParse($env:PI_PASTE_RETENTION_MS, [ref]$PasteRetentionMs)
}
if ($PasteRetentionMs -lt 0) { $PasteRetentionMs = 0 }
if ($PasteRetentionMs -gt 2000) { $PasteRetentionMs = 2000 }
$MaxTmo      = 300
$IdleExitSec = 3600
if ($env:PI_IDLE_EXIT) { [void][int]::TryParse($env:PI_IDLE_EXIT, [ref]$IdleExitSec) }
$ErrorActionPreference = 'Continue'

$script:build     = '4.0'
$script:instance  = [guid]::NewGuid().ToString('N')
$script:canonical = 'pi-agent.ps1'
try { if ($PSCommandPath) { $script:canonical = $PSCommandPath } } catch {}
$script:caps      = @('envelope', 'hello', 'front', 'worker', 'paste_verified')
$script:tickets   = @{}
$script:resCache  = [ordered]@{}
$script:orphans   = New-Object System.Collections.ArrayList
$script:logFile   = Join-Path $env:TEMP 'ctyun-agent-skill.log'

function Log($m) {
    $line = "[{0}] {1}" -f (Get-Date -Format 'HH:mm:ss.fff'), $m
    Write-Host $line
    try {
        if ((Test-Path $script:logFile) -and (Get-Item $script:logFile).Length -gt 1MB) { Remove-Item $script:logFile -Force }
        Add-Content -LiteralPath $script:logFile -Value $line -Encoding utf8
    } catch {}
}
function Get-Sig([string]$tag, [string]$id, [string]$extra, [string]$b64) {
    if (-not $PSK) { return 'nosig' }
    $h = $null
    try {
        $h = New-Object System.Security.Cryptography.HMACSHA256 (, [Text.Encoding]::UTF8.GetBytes($PSK))
        $msg = [Text.Encoding]::UTF8.GetBytes(("{0}|{1}|{2}|{3}" -f $tag, $id, $extra, $b64))
        return ([BitConverter]::ToString($h.ComputeHash($msg)).Replace('-', '').Substring(0, 32).ToLowerInvariant())
    } catch { return '' }
    finally { if ($h) { $h.Dispose() } }
}
function Sig-OK([string]$tag, [string]$id, [string]$extra, [string]$b64, [string]$sig) {
    if (-not $PSK) { return ($sig -eq 'nosig') }
    if ($sig -notmatch '^[0-9a-f]{32}$') { return $false }
    $want = Get-Sig $tag $id $extra $b64
    if (-not $want) { return $false }
    return ($want -eq $sig)
}
function ClipGet { try { return [Windows.Forms.Clipboard]::GetText() } catch { return $null } }
function ClipSet([string]$v, [int]$retries = 20, [int]$delayMs = 60) {
    if ([string]::IsNullOrEmpty($v)) { $v = ' ' }
    for ($i = 0; $i -lt $retries; $i++) {
        try { [Windows.Forms.Clipboard]::SetText($v); return $true } catch { Start-Sleep -Milliseconds $delayMs }
    }
    return $false
}
function ClipSeq { return [Win32.Native]::GetClipboardSequenceNumber() }

# ---------------------------------------------------------------- envelope
function Build-Env([bool]$ok, [string]$kind, [string]$err, $meta, [int]$total) {
    $o = [ordered]@{ v = 2; ok = $ok; kind = $kind; err = $err; meta = $meta;
                     total = $total; inst = $script:instance }
    $json = $o | ConvertTo-Json -Compress -Depth 6
    return '[PI:ENV]' + [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($json)) + '#END#'
}
function Res-Frame([string]$id, [string]$text) {
    $b   = [Convert]::ToBase64String([Text.Encoding]::UTF8.GetBytes($text))
    $sig = Get-Sig 's' $id ([string]$b.Length) $b
    return "#PI#res#$id#$($b.Length)#$sig#$b#END"
}
function Cache-Res([string]$id, [string]$frame, [string]$text, [string]$reqKey) {
    if ($script:resCache.Contains($id)) { $script:resCache.Remove($id) }
    $script:resCache[$id] = @{ frame = $frame; text = $text; key = $reqKey }
    while ($script:resCache.Count -gt 64) { $script:resCache.RemoveAt(0) }
}
function Send-Res([string]$id, [string]$body, [bool]$raw, [bool]$ok, [string]$kind,
                  [string]$err, $meta, [int]$total = -1, [string]$reqKey = '') {
    $text = $body
    if (-not $raw) {
        $t = $total
        if ($t -lt 0) { $t = [int]$body.Length }
        $text = $body + (Build-Env $ok $kind $err $meta $t)
    }
    $f = Res-Frame $id $text
    $script:lastResId = $id
    $script:lastResFrame = $f
    if ($reqKey) { Cache-Res $id $f $text $reqKey }
    return ClipSet $f
}
function Send-Raw([string]$id, [string]$body) {
    return Send-Res $id $body $true $true 'comm' $null @{}
}
function Send-Refusal([string]$id, [string]$code, $meta) {
    # a refusal is never cached: the original entry (if any) must survive
    $f = Res-Frame $id ((Build-Env $false 'comm' $code $meta 0))
    return ClipSet $f
}

# ------------------------------------------------------------ target check
function Get-ProcStart([int]$procId) {
    try {
        $p = Get-Process -Id $procId -ErrorAction Stop
        return $p.StartTime.ToUniversalTime().Ticks.ToString()
    } catch { return '' }
}
function Test-Target($hwnd, $targetPid, $procStart, $needVisible = $true) {
    # NB: no parameter may be named $pid - PowerShell's automatic $PID is
    # case-insensitive and read-only, so binding such a parameter fails at
    # call time even though the file parses perfectly.
    $hv = 0
    try { $hv = [int64]$hwnd } catch { return @{ ok = $false; err = 'E_BAD_HWND' } }
    if ($hv -le 0) { return @{ ok = $false; err = 'E_BAD_HWND' } }
    $h = [IntPtr]$hv
    if (-not [PIW.U]::IsWindow($h)) { return @{ ok = $false; err = 'E_NO_WINDOW' } }
    if ($needVisible -and -not [PIW.U]::IsWindowVisible($h)) { return @{ ok = $false; err = 'E_WINDOW_HIDDEN' } }
    $wpid = [uint32]0
    [void][PIW.U]::GetWindowThreadProcessId($h, [ref]$wpid)
    $wantPid = 0
    try { if ($null -ne $targetPid) { $wantPid = [int]$targetPid } } catch { return @{ ok = $false; err = 'E_BAD_PID' } }
    if ($wantPid -le 0) { return @{ ok = $false; err = 'E_PID_REQUIRED' } }
    if ([int]$wpid -ne $wantPid) { return @{ ok = $false; err = 'E_PID_MISMATCH' } }
    # the process start time is always required and always compared: an empty
    # value used to skip the check, which made a recycled PID look identical
    $wantStart = [string]$procStart
    if (-not $wantStart) { return @{ ok = $false; err = 'E_START_REQUIRED' } }
    $start = Get-ProcStart $wantPid
    if (-not $start) { return @{ ok = $false; err = 'E_PROC_GONE' } }
    if ($wantStart -ne $start) { return @{ ok = $false; err = 'E_PROC_RESTARTED' } }
    return @{ ok = $true; err = $null; pid = [int]$wpid; start = $start; hwnd = $hv }
}

# ------------------------------------------- truncation / retention bounds
function Trim-Chunk([string]$s, [int]$maxLen = -1) {
    # A chunk must never end on a lone high surrogate: the next chunk would
    # then start with the low half and the concatenated text would be invalid
    # (or one unit would silently vanish, which used to stall the slice loop).
    if ($null -eq $s) { return '' }
    if ($maxLen -ge 0 -and $s.Length -gt $maxLen) { $s = $s.Substring(0, $maxLen) }
    while ($s.Length -gt 1 -and [char]::IsHighSurrogate($s[$s.Length - 1])) {
        $s = $s.Substring(0, $s.Length - 1)
    }
    return $s
}
function Get-Retained([string]$text, [int]$maxKeep) {
    # -> @{ text; cap; total }.  'cap' is the length actually retained, which
    # is what the host must use as the slice limit: reporting the configured
    # maximum instead made the host ask for one unit that no longer existed and
    # the transfer stopped on the last unit instead of ending cleanly.
    if ($null -eq $text) { $text = '' }
    $total = [int]$text.Length
    $keep = [Math]::Min($total, [Math]::Max(0, [int]$maxKeep))
    $big = Trim-Chunk $text $keep
    return @{ text = $big; cap = [int]$big.Length; total = $total }
}

# ------------------------------------------------------- payload execution
function Get-OrphanStats {
    # Independent of the per-request watchdog: a later request's Tick/Idle must
    # not give abandoned work a fresh lease.  Only *count + oldest age* matter.
    $oldest = 0
    $now = Get-Date
    for ($i = $script:orphans.Count - 1; $i -ge 0; $i--) {
        $o = $script:orphans[$i]
        $done = $false
        try { $done = $o.async.AsyncWaitHandle.WaitOne(0) } catch { $done = $true }
        if ($done) {
            try { [void]$o.ps.EndInvoke($o.async) } catch {}
            try { $o.ps.Dispose() } catch {}
            try { [void]$script:orphans.RemoveAt($i) } catch {}
            continue
        }
        try {
            $age = [int]($now - $o.at).TotalSeconds
            if ($age -gt $oldest) { $oldest = $age }
            if ($age -gt $MaxOrphanAge) {
                # blocked in COM/native code: stopping it would block this loop,
                # so the reference is dropped and the age policy retires the
                # whole process instead (see the orphan pressure check below).
                Log ('orphan age ' + $age + 's > ' + $MaxOrphanAge + 's, written off')
                try { [void]$script:orphans.RemoveAt($i) } catch {}
            }
        } catch { try { [void]$script:orphans.RemoveAt($i) } catch {} }
    }
    $stats = @{ count = $script:orphans.Count; oldest = [int]$oldest }
    try { [PI.Watchdog]::Orphans($stats.count, ([int64]$oldest * 1000)) } catch {}
    return $stats
}
function Reap-Orphans { [void](Get-OrphanStats) }
function Invoke-Isolated([string]$code, [int]$timeoutSec) {
    $ps = [PowerShell]::Create()
    $abandoned = $false
    try {
        $wrapper = @"
`$ErrorActionPreference = 'Continue'
`$PI_AGENT = `$true
try { (& {
$code
    }) *>&1 | Out-String -Width 65536 }
catch { "ERR: `$(`$_.Exception.Message)`n`$(`$_.InvocationInfo.PositionMessage)" }
"@
        [void]$ps.AddScript($wrapper)
        $async = $ps.BeginInvoke()
        if (-not $async.AsyncWaitHandle.WaitOne([Math]::Max(1, $timeoutSec) * 1000)) {
            # fire-and-forget stop; never wait on a COM/native-bound thread here
            try { $null = $ps.BeginStop($null, $null) } catch {}
            $abandoned = $true
            [void]$script:orphans.Add(@{ ps = $ps; async = $async; at = (Get-Date) })
            # the payload may already have run (and had side effects) before it
            # blocked: an abandoned runspace is an unknown outcome, not "never
            # happened".  The host reports status='unknown' and never replays.
            return @{ text = ''; ok = $false; err = "E_TIMEOUT_ABANDONED after ${timeoutSec}s";
                      abandoned = $true; meta = @{ abandoned = $true; outcome = 'unknown' } }
        }
        $text = (($ps.EndInvoke($async)) -join '')
        $hadErr = $ps.HadErrors
        $errText = ''
        if ($hadErr) {
            try { $errText = (($ps.Streams.Error | ForEach-Object { $_.ToString() }) -join '; ') } catch {}
        }
        return @{ text = $text; ok = (-not $hadErr); err = $(if ($hadErr) { 'E_PS_ERROR: ' + $errText } else { $null }); abandoned = $false; meta = @{} }
    } catch {
        return @{ text = ''; ok = $false; err = 'E_HOST: ' + $_.Exception.Message; abandoned = $false; meta = @{} }
    } finally {
        if (-not $abandoned) { try { $ps.Dispose() } catch {} }
    }
}

# --------------------------------------------- one-shot killable child proc
function Invoke-Worker([string]$code, [int]$timeoutSec, [string]$mode, [string]$auth = 'coop', [scriptblock]$JobFactory = $null) {
    # Self-contained on purpose: the offline tests extract this function from
    # agent.ps1 and run *this* text, not a rewritten copy.
    #
    # Fail closed: the child waits on a gate file before running one line of
    # user code, and the gate is only released after the process has really
    # been assigned to its own Job Object.  If the Job cannot be created or the
    # assignment fails, the child is killed while still waiting -> nothing of
    # the payload ever ran (E_JOB_UNAVAILABLE / E_JOB_ASSIGN_FAILED).
    if (-not ('PIJ.Job' -as [type])) {
        Add-Type -Namespace PIJ -Name Job -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("kernel32.dll", CharSet=System.Runtime.InteropServices.CharSet.Unicode)]
static extern System.IntPtr CreateJobObject(System.IntPtr a, string name);
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
static extern bool AssignProcessToJobObject(System.IntPtr job, System.IntPtr proc);
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
static extern bool TerminateJobObject(System.IntPtr job, uint code);
[System.Runtime.InteropServices.DllImport("kernel32.dll")]
static extern bool CloseHandle(System.IntPtr h);
public static System.IntPtr Create() { return CreateJobObject(System.IntPtr.Zero, null); }
public static bool Add(System.IntPtr job, System.IntPtr proc) { return AssignProcessToJobObject(job, proc); }
public static bool Kill(System.IntPtr job, uint code) { return TerminateJobObject(job, code); }
public static void Close(System.IntPtr job) { CloseHandle(job); }
'@
    }
    if ($timeoutSec -lt 1) { $timeoutSec = 1 }
    if ($timeoutSec -gt 600) { $timeoutSec = 600 }
    $tag = [guid]::NewGuid().ToString('N').Substring(0, 8)
    $outFile = Join-Path $env:TEMP ('pi-worker-' + $tag + '.txt')
    $gateFile = Join-Path $env:TEMP ('pi-worker-' + $tag + '.gate')
    $gateFailFile = $gateFile + '.fail'
    $inner = @"
`$ErrorActionPreference = 'Continue'
`$Error.Clear()
`$PI_AUTH = '$auth'
# no user code runs until the parent confirms the Job Object assignment
`$gate = '$gateFile'
`$gateDeadline = [DateTime]::UtcNow.AddSeconds(60)
while (-not (Test-Path -LiteralPath `$gate)) {
  if ([DateTime]::UtcNow -gt `$gateDeadline) {
    try { [IO.File]::WriteAllText('$gateFailFile', 'E_JOB_GATE_TIMEOUT') } catch {}
    exit 9
  }
  Start-Sleep -Milliseconds 25
}
try {
  `$o = (& {
$code
  }) *>&1 | Out-String -Width 65536
  `$nerr = @(`$Error).Count
  [IO.File]::WriteAllText('$outFile', `$o, (New-Object Text.UTF8Encoding(`$false)))
  if (`$nerr -gt 0) { exit 2 }
  exit 0
} catch {
  [IO.File]::WriteAllText('$outFile', ('ERR: ' + `$_.Exception.Message), (New-Object Text.UTF8Encoding(`$false)))
  exit 1
}
"@
    $enc = [Convert]::ToBase64String([Text.Encoding]::Unicode.GetBytes($inner))
    $psi = New-Object System.Diagnostics.ProcessStartInfo
    $psi.FileName = 'powershell.exe'
    $wargs = @('-NoLogo', '-NoProfile', '-NonInteractive', '-ExecutionPolicy', 'Bypass')
    if ($mode -eq 'sta') { $wargs += '-Sta' } else { $wargs += '-Mta' }
    $wargs += @('-EncodedCommand', $enc)
    $psi.Arguments = ($wargs -join ' ')
    $psi.UseShellExecute = $false
    $psi.CreateNoWindow = $true
    $proc = $null
    $job = [IntPtr]::Zero
    $killed = $false
    $meta = @{ worker = $true; mode = $(if ($mode -eq 'sta') { 'sta' } else { 'mta' }); auth = $auth }
    try {
        $proc = [System.Diagnostics.Process]::Start($psi)
        # Job binding is mandatory now: a grandchild that escapes the job can
        # outlive the timeout, so a worker only runs when Add() truly succeeded.
        # $JobFactory is a test hook (returns @{ job = <IntPtr>; add = <bool> }).
        $assigned = $false
        try {
            if ($JobFactory) {
                $mk = & $JobFactory
                if ($mk -and $mk.job) { $job = [IntPtr]$mk.job }
                if ($job -ne [IntPtr]::Zero -and $mk.add -ne $false) {
                    $assigned = [PIJ.Job]::Add($job, $proc.Handle)
                }
            } else {
                $job = [PIJ.Job]::Create()
                if ($job -ne [IntPtr]::Zero) {
                    $assigned = [PIJ.Job]::Add($job, $proc.Handle)
                }
            }
        } catch { $assigned = $false }
        if ($assigned) { $meta.job = 'assigned' }
        elseif ($job -eq [IntPtr]::Zero) { $meta.job = 'unavailable' }
        else { $meta.job = 'assign_failed' }
        if (-not $assigned) {
            # the child is still parked on the gate: kill our own handle only
            $killed = $true
            try { $proc.Kill() } catch {}
            try { [void]$proc.WaitForExit(3000) } catch {}
            $meta.exit = -1; $meta.killed = $true; $meta.have_output = $false
            $meta.pid = $(if ($proc) { try { $proc.Id } catch { 0 } } else { 0 })
            $why = $(if ($meta.job -eq 'unavailable') { 'E_JOB_UNAVAILABLE' } else { 'E_JOB_ASSIGN_FAILED' })
            return @{ text = ''; ok = $false; err = $why; meta = $meta }
        }
        # release the gate only now, with the Job binding confirmed
        try { [IO.File]::WriteAllText($gateFile, 'go') }
        catch {
            $killed = $true
            try { [void][PIJ.Job]::Kill($job, 1) } catch {}
            try { $proc.Kill() } catch {}
            try { [void]$proc.WaitForExit(3000) } catch {}
            $meta.exit = -1; $meta.killed = $true; $meta.have_output = $false
            return @{ text = ''; ok = $false; err = 'E_JOB_GATE'; meta = $meta }
        }
        if (-not $proc.WaitForExit([Math]::Max(1, $timeoutSec) * 1000)) {
            $killed = $true
            if ($job -ne [IntPtr]::Zero) { try { [void][PIJ.Job]::Kill($job, 1) } catch {} }
            try { $proc.Kill() } catch {}
            try { [void]$proc.WaitForExit(3000) } catch {}
        }
        $text = ''
        $haveFile = Test-Path -LiteralPath $outFile
        if ($haveFile) {
            try { $text = [IO.File]::ReadAllText($outFile, [Text.Encoding]::UTF8) } catch { $haveFile = $false }
        }
        $exit = -1
        try { if ($proc) { $exit = $proc.ExitCode } } catch { $exit = -1 }
        $meta.exit = $exit
        $meta.killed = $killed
        $meta.pid = $(if ($proc) { try { $proc.Id } catch { 0 } } else { 0 })
        $meta.have_output = [bool]$haveFile
        if ($killed) {
            if (-not $haveFile) {
                # the child was released and then killed on timeout before its
                # result file appeared: it may already have applied the side
                # effect.  Job/gate refusals returned earlier and stay definite.
                $meta.outcome = 'unknown'
            }
            return @{ text = $text; ok = $false; err = "E_WORKER_TIMEOUT after ${timeoutSec}s"; meta = $meta }
        }
        if (Test-Path -LiteralPath $gateFailFile) {
            # the child gave up waiting for the Job gate: its own exit code is
            # not a payload result and the payload never ran
            return @{ text = ''; ok = $false; err = 'E_JOB_GATE'; meta = $meta }
        }
        if ($exit -ne 0) {
            return @{ text = $text; ok = $false; err = "E_WORKER_EXIT $exit"; meta = $meta }
        }
        if (-not $haveFile) {
            # exit 0 but no result file: the payload may have run and its
            # side effect may have landed before the child terminated.  Mark
            # the outcome unknown instead of claiming a definite failure; the
            # host reports status='unknown' and never replays it.
            $meta.outcome = 'unknown'
            return @{ text = ''; ok = $false; err = 'E_WORKER_NO_OUTPUT'; meta = $meta }
        }
        return @{ text = $text; ok = $true; err = $null; meta = $meta }
    } catch {
        return @{ text = ''; ok = $false; err = 'E_WORKER: ' + $_.Exception.Message; meta = $meta }
    } finally {
        try { if ($proc) { $proc.Dispose() } } catch {}
        try { if ($job -ne [IntPtr]::Zero) { [PIJ.Job]::Close($job) } } catch {}
        try { if (Test-Path -LiteralPath $outFile) { Remove-Item -LiteralPath $outFile -Force } } catch {}
        try { if (Test-Path -LiteralPath $gateFile) { Remove-Item -LiteralPath $gateFile -Force } } catch {}
        try { if (Test-Path -LiteralPath $gateFailFile) { Remove-Item -LiteralPath $gateFailFile -Force } } catch {}
    }
}

# -------------------------------------------------------------- input verbs
$script:TicketOps = @('focus', 'paste', 'type_text', 'key_nav', 'click_center',
                      'uia_setvalue', 'uia_invoke', 'submit_key')

function Test-PeerBinding($m) {
    # The host prefixes its cached hello identity on every request that can
    # cause a side effect.  This check runs BEFORE any verb is dispatched, so a
    # request composed for another (or a restarted) agent instance can never
    # write anything here.  No extra round trip is involved.
    if (-not $m) { return @{ ok = $false; err = 'E_PEER_UNBOUND' } }
    if ([string]$m.inst -ne [string]$script:instance) {
        return @{ ok = $false; err = 'E_INSTANCE_CHANGED' }
    }
    if ($m.host -and [string]$m.host -ne [string]$env:COMPUTERNAME) {
        return @{ ok = $false; err = 'E_HOST_CHANGED' }
    }
    if ($m.user -and [string]$m.user -ne [string]$env:USERNAME) {
        return @{ ok = $false; err = 'E_USER_CHANGED' }
    }
    return @{ ok = $true; err = $null }
}

function Test-Ticket($j, [string]$op) {
    # Every check is redone here, guest side: the ticket a client holds is only
    # a *reference*.  Its scope, target and expiry live in this process, use
    # this process's clock, and a ticket for A can never act on B.
    if (-not $j) { return @{ ok = $false; err = 'E_TICKET_UNKNOWN' } }
    # one field contract: 'id'; the old 'ticket' name is still normalised here
    $tid = [string]$j.id
    if (-not $tid) { $tid = [string]$j.ticket }
    if (-not $tid) { return @{ ok = $false; err = 'E_TICKET_UNKNOWN' } }
    if (-not $script:tickets.ContainsKey($tid)) { return @{ ok = $false; err = 'E_TICKET_UNKNOWN' } }
    $t = $script:tickets[$tid]
    if ($t.released) { return @{ ok = $false; err = 'E_TICKET_RELEASED' } }
    if ($script:TicketOps -notcontains $op) { return @{ ok = $false; err = 'E_OP_UNKNOWN:' + $op } }
    $now = [int][Math]::Floor([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())
    if ([string]$t.host -ne [string]$env:COMPUTERNAME) {
        $t.released = $true; return @{ ok = $false; err = 'E_HOST_CHANGED' }
    }
    if ([string]$t.user -ne [string]$env:USERNAME) {
        $t.released = $true; return @{ ok = $false; err = 'E_USER_CHANGED' }
    }
    # a ticket granted to another agent instance must never act here
    if ([string]$t.instance -ne [string]$script:instance) {
        $t.released = $true; return @{ ok = $false; err = 'E_TICKET_INSTANCE_CHANGED' }
    }
    if ($now -ge [int64]$t.expires) {
        $t.released = $true; return @{ ok = $false; err = 'E_TICKET_EXPIRED' }
    }
    if (@($t.ops) -notcontains $op) { return @{ ok = $false; err = 'E_OP_NOT_GRANTED:' + $op } }
    # the process start time is part of the target identity: never optional
    if (-not [string]$j.proc_start) { return @{ ok = $false; err = 'E_START_REQUIRED' } }
    $reqH = 0
    try { $reqH = [int64]$j.hwnd } catch { return @{ ok = $false; err = 'E_BAD_HWND' } }
    $reqP = 0
    try { $reqP = [int]$j.pid } catch { return @{ ok = $false; err = 'E_BAD_PID' } }
    if ($reqH -ne [int64]$t.hwnd -or $reqP -ne [int]$t.pid -or
        [string]$j.proc_start -ne [string]$t.proc_start) {
        return @{ ok = $false; err = 'E_TICKET_TARGET_MISMATCH' }
    }
    $chk = Test-Target $j.hwnd $j.pid $j.proc_start
    if (-not $chk.ok) { return @{ ok = $false; err = $chk.err } }
    return @{ ok = $true; err = $null; chk = $chk; ticket = $t }
}

function Test-Cooperative($j) {
    # Default mode: type only into a window that is ALREADY in front.  Nothing
    # is focused, raised or clicked by the agent in this mode.
    $chk = Test-Target $j.hwnd $j.pid $j.proc_start
    if (-not $chk.ok) { return @{ ok = $false; err = $chk.err; chk = $null } }
    $fg = [int64][PIW.U]::GetForegroundWindow()
    if ($fg -ne [int64]$chk.hwnd) {
        return @{ ok = $false; chk = $chk
                  err = 'E_NOT_FOREGROUND_COOP'
                  meta = @{ stage = 'foreground'; fg = $fg; target = [int64]$chk.hwnd } }
    }
    return @{ ok = $true; err = $null; chk = $chk }
}

function Resolve-Input($j, [string]$op) {
    # 'takeover' needs a ticket that grants $op; anything else must satisfy the
    # cooperative rule.  There is no third, implicit "just focus it" path.
    if ([string]$j.mode -eq 'takeover') {
        $tv = Test-Ticket $j $op
        if (-not $tv.ok) { return @{ ok = $false; err = $tv.err; meta = @{ stage = 'ticket'; op = $op } } }
        return @{ ok = $true; err = $null; chk = $tv.chk; takeover = $true }
    }
    $cv = Test-Cooperative $j
    return @{ ok = $cv.ok; err = $cv.err; chk = $cv.chk; meta = $cv.meta; takeover = $false }
}

function Get-PasteRetention($j) {
    # One effective retention value for the whole paste: the caller's request
    # clamped to the daemon bounds, else the daemon default.  A request that is
    # not an integer is refused here - it must never reach the clipboard path,
    # and it must never be silently swapped for the default either.
    if ($null -eq $j -or $null -eq $j.retention_ms) {
        return @{ ok = $true; ms = [int]$PasteRetentionMs; err = $null }
    }
    $n = 0
    if (-not [int]::TryParse([string]$j.retention_ms, [ref]$n)) {
        return @{ ok = $false; ms = 0; err = 'E_BAD_RETENTION' }
    }
    if ($n -lt 0) { $n = 0 }
    if ($n -gt 2000) { $n = 2000 }
    return @{ ok = $true; ms = [int]$n; err = $null }
}

function Invoke-Paste($j) {
    # Order matters and is the whole point of this function:
    #   1. authorise + verify the target (ticket, or already-foreground coop)
    #   2. only a granted ticket may focus; coop never touches the foreground
    #   3. write our text to the clipboard
    #   4. immediately before injecting, re-verify the SAME window identity, the
    #      foreground, and that the slot still holds THIS text
    #   5. inject Ctrl+V, then keep our text for a bounded time and report
    #      'injected_unverified' - never a completion claim, never a submit
    $rt = Get-PasteRetention $j
    if (-not $rt.ok) { return @{ ok = $false; err = $rt.err; meta = @{ stage = 'retention' } } }
    $retMs = [int]$rt.ms
    $rv = Resolve-Input $j 'paste'
    if (-not $rv.ok) { return @{ ok = $false; err = $rv.err; meta = $rv.meta } }
    $chk = $rv.chk
    $txt = [string]$j.text
    if ([string]::IsNullOrEmpty($txt)) { return @{ ok = $false; err = 'E_EMPTY_TEXT'; meta = @{ stage = 'verify' } } }
    if ($rv.takeover) {
        if (-not [PIW.U]::Focus([IntPtr]$chk.hwnd)) {
            return @{ ok = $false; err = 'E_NO_FOREGROUND'; meta = @{ stage = 'focus'; injected = 0 } }
        }
    }
    if (-not (ClipSet $txt)) { return @{ ok = $false; err = 'E_CLIPBOARD_WRITE'; meta = @{ stage = 'clipboard' } } }
    $wroteSeq = [int64](ClipSeq)
    Start-Sleep -Milliseconds 60
    # the window may have been switched, closed or restarted in the meantime,
    # and the slot may have been rewritten: check both, right before SendInput
    $re = Test-Target $j.hwnd $j.pid $j.proc_start
    if (-not $re.ok) { return @{ ok = $false; err = $re.err; meta = @{ stage = 'recheck'; injected = 0 } } }
    $fg = [int64][PIW.U]::GetForegroundWindow()
    if ($fg -ne [int64]$re.hwnd) {
        return @{ ok = $false; err = 'E_NO_FOREGROUND'
                  meta = @{ stage = 'recheck'; injected = 0; fg = $fg; target = [int64]$re.hwnd } }
    }
    $cur = ClipGet
    if ($null -eq $cur -or $cur -ne $txt -or ([int64](ClipSeq)) -ne $wroteSeq) {
        return @{ ok = $false; err = 'E_CLIPBOARD_CHANGED'
                  meta = @{ stage = 'recheck'; injected = 0; clip_seq = [int64](ClipSeq) } }
    }
    $sent = [PIW.U]::Combo(0x11, 0x1D, 0x56, 0x2F)
    $meta = @{ stage = 'injected'; injected = [int]$sent; expected = 4
               status = 'injected_unverified'; clip_seq = $wroteSeq
               retention_ms = $retMs
               mode = $(if ($rv.takeover) { 'takeover' } else { 'coop' })
               fg = [int64][PIW.U]::GetForegroundWindow() }
    if ($sent -ne 4) {
        return @{ ok = $false; err = ('E_SENDINPUT_PARTIAL {0}/4' -f $sent); meta = $meta }
    }
    # Bounded retention: leave our text in the slot for a while so a slow target
    # can still paste it.  Not a proof that anything was consumed - a slow or
    # busy application may never read the clipboard at all.
    if ($retMs -gt 0) {
        $deadline = (Get-Date).AddMilliseconds($retMs)
        while ((Get-Date) -lt $deadline) {
            if (([int64](ClipSeq)) -ne $wroteSeq) { break }   # someone took the slot
            Start-Sleep -Milliseconds 50
        }
    }
    return @{ ok = $true; err = $null; meta = $meta }
}

function Invoke-Key($j) {
    $vk = 0
    try { $vk = [int]$j.vk } catch { return @{ ok = $false; err = 'E_BAD_VK'; meta = @{} } }
    if ($vk -le 0 -or $vk -gt 255) { return @{ ok = $false; err = 'E_BAD_VK'; meta = @{} } }
    $isSubmit = ($vk -eq 13 -or $vk -eq 10)
    $op = 'key_nav'
    if ($isSubmit) {
        # a focus/paste ticket never authorises Enter: submit is its own grant
        if (-not $j.submit) { return @{ ok = $false; err = 'E_SUBMIT_NOT_CONFIRMED'; meta = @{} } }
        $op = 'submit_key'
        if ([string]$j.mode -ne 'takeover') {
            return @{ ok = $false; err = 'E_SUBMIT_NEEDS_TICKET'; meta = @{} }
        }
    }
    $rv = Resolve-Input $j $op
    if (-not $rv.ok) { return @{ ok = $false; err = $rv.err; meta = $rv.meta } }
    $chk = $rv.chk
    $sc = [uint16][int]$j.scan
    if ($rv.takeover) {
        if (-not [PIW.U]::Focus([IntPtr]$chk.hwnd)) {
            return @{ ok = $false; err = 'E_NO_FOREGROUND'; meta = @{ stage = 'focus'; injected = 0 } }
        }
        if ([int64][PIW.U]::GetForegroundWindow() -ne [int64]$chk.hwnd) {
            return @{ ok = $false; err = 'E_NO_FOREGROUND'; meta = @{ stage = 'focus'; injected = 0 } }
        }
    }
    $down = [PIW.U]::KeyDown([uint16]$vk, $sc)
    Start-Sleep -Milliseconds 60
    $up = [PIW.U]::KeyUp([uint16]$vk, $sc)
    $injected = [int]$down + [int]$up
    $meta = @{ stage = 'injected'; injected = $injected; expected = 2
               status = 'injected_unverified'; vk = [int]$vk; scan = [int]$sc
               submit = [bool]$isSubmit
               mode = $(if ($rv.takeover) { 'takeover' } else { 'coop' }) }
    if ($injected -ne 2) { return @{ ok = $false; err = ('E_SENDINPUT_PARTIAL {0}/2' -f $injected); meta = $meta } }
    return @{ ok = $true; err = $null; meta = $meta }
}

function Resolve-WorkerAuth($a) {
    # Normalise the worker's ticket reference once, here.  The host may send the
    # canonical 'id' (legacy 'ticket' still accepted), but the *requested*
    # target must be the ticket's own hwnd+pid+process-start - the start time
    # is never dropped, otherwise a recycled pid would look identical.
    if (-not $a) { return @{ ok = $true; err = $null; authz = 'coop'; chk = $null } }
    $tid = [string]$a.id
    if (-not $tid) { $tid = [string]$a.ticket }
    $j = [pscustomobject]@{
        id = $tid; mode = 'takeover'
        hwnd = $a.want_hwnd; pid = $a.want_pid
        proc_start = [string]$a.want_proc_start
    }
    $tv = Test-Ticket $j ([string]$a.op)
    if (-not $tv.ok) { return @{ ok = $false; err = $tv.err; authz = 'deny'; chk = $null } }
    return @{ ok = $true; err = $null; authz = 'ticket'; chk = $tv.chk }
}

function Invoke-Front([string]$mode, $j) {
    if ($mode -eq 'grant') {
        $ttl = 0
        try { $ttl = [int]$j.ttl_s } catch { $ttl = 0 }
        if ($ttl -le 0 -or $ttl -gt 300) { return @{ ok = $false; err = 'E_TTL_RANGE' } }
        if ([string]$j.host -ne [string]$env:COMPUTERNAME) { return @{ ok = $false; err = 'E_HOST_CHANGED' } }
        if ([string]$j.user -ne [string]$env:USERNAME) { return @{ ok = $false; err = 'E_USER_CHANGED' } }
        # a grant must name the peer instance it was approved for, and it is
        # stored with the ticket so later ops cannot drift to another instance
        if (-not $j.instance) { return @{ ok = $false; err = 'E_INSTANCE_REQUIRED' } }
        if ([string]$j.instance -ne [string]$script:instance) {
            return @{ ok = $false; err = 'E_INSTANCE_CHANGED' }
        }
        $ops = @()
        foreach ($o in @($j.ops)) {
            $s = [string]$o
            if (-not $s) { continue }
            if ($script:TicketOps -notcontains $s) { return @{ ok = $false; err = 'E_OP_UNKNOWN:' + $s } }
            $ops += $s
        }
        if ($ops.Count -eq 0) { return @{ ok = $false; err = 'E_OPS_EMPTY' } }
        if (-not $j.id) { return @{ ok = $false; err = 'E_TICKET_ID_REQUIRED' } }
        $chk = Test-Target $j.hwnd $j.pid $j.proc_start
        if (-not $chk.ok) { return @{ ok = $false; err = $chk.err } }
        # the guest clock decides when this ticket dies; a client-supplied
        # 'issued' is ignored outright, so it can never extend its own life
        $now = [int][Math]::Floor([DateTimeOffset]::UtcNow.ToUnixTimeSeconds())
        $expires = $now + $ttl
        $script:tickets[[string]$j.id] = @{
            id = [string]$j.id; hwnd = [int64]$j.hwnd; pid = [int]$j.pid
            proc_start = [string]$j.proc_start; ops = $ops
            issued = $now; expires = $expires; ttl_s = $ttl; released = $false
            instance = [string]$j.instance
            host = [string]$env:COMPUTERNAME; user = [string]$env:USERNAME
        }
        Log ('FRONT grant ' + $j.id + ' hwnd=' + $j.hwnd + ' ttl=' + $ttl + 's ops=' + ($ops -join ','))
        return @{ ok = $true; err = $null; meta = @{ stage = 'granted'; ticket = [string]$j.id
                   expires = $expires } }
    }
    $tv = Test-Ticket $j 'focus'
    if (-not $tv.ok) { return @{ ok = $false; err = $tv.err; meta = @{ stage = 'ticket' } } }
    $focused = [PIW.U]::Focus([IntPtr]$tv.chk.hwnd)
    $fg = [int64][PIW.U]::GetForegroundWindow()
    $meta = @{ stage = 'focus'; focused = $focused; fg = $fg; target = [int64]$tv.chk.hwnd }
    if (-not $focused -or $fg -ne [int64]$tv.chk.hwnd) {
        return @{ ok = $false; err = 'E_NO_FOREGROUND'; meta = $meta }
    }
    return @{ ok = $true; err = $null; meta = $meta }
}

function Invoke-Release([string]$tid) {
    if (-not $script:tickets.ContainsKey($tid)) { return @{ ok = $false; err = 'E_TICKET_UNKNOWN' } }
    $script:tickets[$tid].released = $true
    $script:tickets.Remove($tid)
    Log ('FRONT release ' + $tid)
    return @{ ok = $true; err = $null; meta = @{ stage = 'released'; ticket = $tid } }
}

function Invoke-Hello {
    $o = [ordered]@{
        proto = 2; agent_ver = $script:build
        build_hash = (Get-FileHash -LiteralPath $script:canonical -Algorithm SHA256 -ErrorAction SilentlyContinue).Hash
        instance = $script:instance
        host = [string]$env:COMPUTERNAME; user = [string]$env:USERNAME
        pid = $PID; start = (Get-ProcStart $PID)
        caps = $script:caps
        canonical = $script:canonical
        idle_exit_s = $IdleExitSec
        psk = $(if ($PSK) { 'on' } else { 'off' })
        stale_tickets = $script:tickets.Count
    }
    if (-not $o.build_hash) { $o.build_hash = 'unknown' }
    return ($o | ConvertTo-Json -Compress -Depth 4)
}

if ([Threading.Thread]::CurrentThread.GetApartmentState() -ne 'STA') {
    Write-Host 'CRITICAL: not STA. Start with: powershell.exe -Sta -File agent.ps1' -ForegroundColor Red
    exit 1
}
if (-not [PI.Single]::Acquire()) {
    Write-Host 'another pi agent is already running - exiting' -ForegroundColor Yellow
    exit 0
}
[PI.Watchdog]::Start()

Write-Host '=========================================================='
Write-Host ' PI clipboard agent v4'
Write-Host (' host={0}  user={1}  pid={2}  psk={3}  idleexit={4}s  hmac=32hex' -f `
    $env:COMPUTERNAME, $env:USERNAME, $PID, $(if ($PSK) { 'on' } else { 'off' }), $IdleExitSec)
Write-Host (' instance={0}  script={1}' -f $script:instance, $script:canonical)
Write-Host ' close this window to stop (or send payload STOP)'
Write-Host '=========================================================='
Log ('agent start pid=' + $PID + ' v' + $script:build + ' instance=' + $script:instance +
     ' inputStruct=' + [PIW.U]::StructSize() + 'B idleexit=' + $IdleExitSec + ' script=' + $script:canonical)
if ([PIW.U]::StructSize() -ne 40) { Write-Host ('WARN: INPUT struct is {0}B, expected 40B on x64' -f [PIW.U]::StructSize()) -ForegroundColor Yellow }

$seen      = New-Object 'System.Collections.Generic.Queue[string]'
$lastSeq   = [uint32]0
$reqs      = 0
$lastReqAt = Get-Date
$big       = ''
$bigId     = ''
$bigTotal  = 0
try { $Host.UI.RawUI.WindowTitle = 'pi agent v4 | idle | reqs=0' } catch {}

while ($true) {
    try {
        if (((Get-Date) - $lastReqAt).TotalSeconds -gt $IdleExitSec) { Log "idle for ${IdleExitSec}s, exiting"; break }
        $orph = Get-OrphanStats
        if ($orph.count -ge $MaxOrphans -and $orph.oldest -ge $MaxOrphanAge) {
            # blocked COM/native work cannot be stopped from this thread; the
            # only bounded exit is to stop the whole (self-owned) process
            Log ('orphan pressure: ' + $orph.count + ' blocked, oldest ' + $orph.oldest + 's -> exiting')
            try { [void](ClipSet '#PI#bye#') } catch {}
            break
        }

        $seq = [Win32.Native]::GetClipboardSequenceNumber()
        if ($seq -ne $lastSeq) {
            $t = ClipGet
            if ($null -eq $t) { Start-Sleep -Milliseconds 120; continue }
            $lastSeq = $seq
            $t = $t.TrimEnd()
            if ($t.Length -ge 12 -and $t.StartsWith('#PI#req#') -and $t.EndsWith('#END')) {
                $inner = $t.Substring(8, $t.Length - 12)
                $p = $inner.Split('#', 5)
                if ($p.Count -eq 5) {
                    $id  = $p[0]
                    $tmo = 25
                    $expLen = -1
                    [void][int]::TryParse($p[1], [ref]$tmo)
                    [void][int]::TryParse($p[2], [ref]$expLen)
                    if ($tmo -lt 1) { $tmo = 1 }
                    if ($tmo -gt $MaxTmo) { $tmo = $MaxTmo }
                    $sig = $p[3]
                    $b64 = $p[4]
                    $okLen = ($expLen -ge 0 -and $b64.Length -eq $expLen)
                    $okSig = Sig-OK 'q' $id ("{0}|{1}" -f $p[1], $p[2]) $b64 $sig
                    $digest = ''
                    try {
                        $sha = [Security.Cryptography.SHA256]::Create()
                        $digest = ([BitConverter]::ToString($sha.ComputeHash([Text.Encoding]::UTF8.GetBytes($b64)))).Replace('-', '')
                        $sha.Dispose()
                    } catch { $digest = '' }

                    if ($okLen -and $okSig -and $digest) {
                        # One id, one request.  The cache stores the request
                        # digest (payload + tmo), so a replay must be the *same*
                        # request; a reused id with a different body is refused
                        # and never overwrites the original cached answer.
                        $reqKey = $digest + '|' + $tmo
                        if ($script:resCache.Contains($id)) {
                            $cached = $script:resCache[$id]
                            if ([string]$cached.key -eq $reqKey) { [void](ClipSet $cached.frame) }
                            else { [void](Send-Refusal $id 'E_ID_REUSED' @{ id = $id }) }
                            continue
                        }
                        if ($seen.Contains($id)) {
                            # answer evicted: re-running could double a side
                            # effect, so fail closed instead of guessing
                            [void](Send-Refusal $id 'E_ID_DUPLICATE' @{ id = $id })
                            continue
                        }
                        $seen.Enqueue($id); while ($seen.Count -gt 64) { [void]$seen.Dequeue() }
                        $lastReqAt = Get-Date

                        if ($b64 -eq 'PING') { [void](Send-Raw $id 'PONG'); continue }
                        if ($b64 -eq 'PI_HELLO') {
                            [void](Send-Res $id (Invoke-Hello) $false $true 'handshake' $null @{} -1 $reqKey)
                            continue
                        }

                        $payload = $null
                        try { $payload = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($b64)) } catch { $payload = $null }
                        if ($null -eq $payload) {
                            [void](Send-Res $id '' $false $false 'comm' 'E_BAD_PAYLOAD' @{} -1 $reqKey)
                            continue
                        }

                        # request binding prefix (the host's cached hello).  It is
                        # stripped here and checked below, before any verb runs.
                        $reqMeta = $null
                        $mm = [regex]::Match($payload, '^PI_META ([A-Za-z0-9+/=]+)\r?\n')
                        if ($mm.Success) {
                            try {
                                $reqMeta = [Text.Encoding]::UTF8.GetString(
                                    [Convert]::FromBase64String($mm.Groups[1].Value)) | ConvertFrom-Json
                            } catch { $reqMeta = $null }
                            $payload = $payload.Substring($mm.Length)
                        }

                        if ($payload -match '^PI_SLICE\s+(\S+)\s+(\d+)\s+(\d+)\s*$') {
                            # Slice answers carry their own envelope, so a
                            # failure is structured (ok=false + err), never a
                            # magic string that could collide with real output.
                            $ep = $Matches[1]; $off = -1; $len = -1
                            $okNums = [int]::TryParse($Matches[2], [ref]$off) -and [int]::TryParse($Matches[3], [ref]$len)
                            $serr = $null
                            if (-not $okNums -or $off -lt 0 -or $len -le 0) { $serr = 'E_SLICE_PARAMS' }
                            elseif ($ep -ne $bigId) { $serr = 'E_SLICE_EPOCH' }
                            elseif ($off -ge $big.Length) { $serr = 'E_SLICE_OFFSET' }
                            if ($serr) {
                                [void](Send-Res $id '' $false $false 'text' $serr `
                                    @{ epoch = $ep; off = $off; len = 0 } ([int]$bigTotal) $reqKey)
                                continue
                            }
                            $len = [Math]::Min($len, $MaxOut)
                            $len = [Math]::Min($len, $big.Length - $off)
                            $chunk = Trim-Chunk ($big.Substring($off, $len))
                            [void](Send-Res $id $chunk $false $true 'text' $null `
                                @{ epoch = $ep; off = $off; len = $chunk.Length } ([int]$bigTotal) $reqKey)
                            continue
                        }

                        # EVERYTHING below can have a side effect.  The peer
                        # binding is checked first, so a request composed for a
                        # different (or restarted) agent instance executes nothing.
                        $bound = Test-PeerBinding $reqMeta
                        if (-not $bound.ok) {
                            Log ('REFUSE ' + $id + ' ' + $bound.err)
                            [void](Send-Res $id '' $false $false 'comm' $bound.err @{ stage = 'bind' } -1 $reqKey)
                            continue
                        }
                        if ($payload.Trim() -eq 'STOP') {
                            [void](Send-Raw $id 'OK')
                            Log 'STOP received (bound), exiting'
                            Start-Sleep -Milliseconds 250
                            [void](ClipSet '#PI#bye#')
                            break
                        }

                        if ($payload -match '^PASTE#(.+)$') {
                            [PI.Watchdog]::Tick((($tmo + 30) * 1000))
                            $j = $null
                            try { $j = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Matches[1])) | ConvertFrom-Json } catch {}
                            $r = if ($j) { Invoke-Paste $j } else { @{ ok = $false; err = 'E_PASTE_PAYLOAD'; meta = @{} } }
                            [PI.Watchdog]::Idle()
                            [void](Send-Res $id '' $false $r.ok 'exec' $r.err $r.meta -1 $reqKey)
                            continue
                        }
                        if ($payload -match '^KEY#(.+)$') {
                            [PI.Watchdog]::Tick((($tmo + 30) * 1000))
                            $j = $null
                            try { $j = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Matches[1])) | ConvertFrom-Json } catch {}
                            $r = if ($j) { Invoke-Key $j } else { @{ ok = $false; err = 'E_KEY_PAYLOAD'; meta = @{} } }
                            [PI.Watchdog]::Idle()
                            [void](Send-Res $id '' $false $r.ok 'exec' $r.err $r.meta -1 $reqKey)
                            continue
                        }
                        if ($payload -match '^FRONT#(grant|focus)#(.+)$') {
                            [PI.Watchdog]::Tick((($tmo + 30) * 1000))
                            $mode = $Matches[1]; $j = $null
                            try { $j = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Matches[2])) | ConvertFrom-Json } catch {}
                            $r = if ($j) { Invoke-Front $mode $j } else { @{ ok = $false; err = 'E_FRONT_PAYLOAD'; meta = @{} } }
                            [PI.Watchdog]::Idle()
                            [void](Send-Res $id '' $false $r.ok 'exec' $r.err $r.meta -1 $reqKey)
                            continue
                        }
                        if ($payload -match '^RELEASE#(.+)$') {
                            $r = Invoke-Release $Matches[1]
                            [void](Send-Res $id '' $false $r.ok 'exec' $r.err $r.meta -1 $reqKey)
                            continue
                        }
                        if ($payload -match '^WORKER#(.+)$') {
                            [PI.Watchdog]::Tick((($tmo + 60) * 1000))
                            $j = $null
                            try { $j = [Text.Encoding]::UTF8.GetString([Convert]::FromBase64String($Matches[1])) | ConvertFrom-Json } catch {}
                            if ($j) {
                                # the child gets the time that is actually left,
                                # minus a margin for spawn and cleanup
                                $wto = [Math]::Max(1, $tmo - 8)
                                try { if ($j.timeout) { $wto = [Math]::Min([int]$j.timeout, $wto) } } catch {}
                                $authz = 'coop'
                                if ($j.auth) {
                                    $av = Resolve-WorkerAuth $j.auth
                                    if (-not $av.ok) {
                                        [PI.Watchdog]::Idle()
                                        [void](Send-Res $id '' $false $false 'worker' $av.err `
                                            @{ stage = 'ticket'; op = [string]$j.auth.op } -1 $reqKey)
                                        continue
                                    }
                                    $authz = $av.authz
                                }
                                $r = Invoke-Worker ([string]$j.code) $wto ([string]$j.mode) $authz
                            } else { $r = @{ text = ''; ok = $false; err = 'E_WORKER_PAYLOAD'; meta = @{} } }
                            [PI.Watchdog]::Idle()
                            $wt = [string]$r.text
                            [void](Send-Res $id $wt $false $r.ok 'worker' $r.err $r.meta ([int]$wt.Length) $reqKey)
                            continue
                        }

                        $reqs++
                        Log ('REQ ' + $id + ' len=' + $payload.Length + ' tmo=' + $tmo + 's')
                        try { $Host.UI.RawUI.WindowTitle = "pi agent v4 | RUN $id | reqs=$reqs" } catch {}
                        $orph = Get-OrphanStats
                        if ($orph.count -ge $MaxOrphans) {
                            [void](Send-Res $id '' $false $false 'comm' 'E_WORKER_SATURATED' `
                                @{ orphans = $orph.count; oldest = $orph.oldest } -1 $reqKey)
                            continue
                        }
                        [PI.Watchdog]::Tick((($tmo + 60) * 1000))
                        $sw = [Diagnostics.Stopwatch]::StartNew()
                        $out = Invoke-Isolated -code $payload -timeoutSec $tmo
                        $sw.Stop()
                        # keep the watchdog armed while an abandoned runspace exists
                        if (-not $out.abandoned) { [PI.Watchdog]::Idle() }
                        $text = $out.text
                        if ($null -eq $text) { $text = '' }

                        $ret      = Get-Retained $text $MaxKeep
                        $big      = $ret.text
                        $bigId    = $id
                        $bigTotal = [int]$ret.total
                        $cap      = [int]$ret.cap      # length actually retained
                        $head     = $text
                        if ($text.Length -gt $MaxOut) {
                            $head = Trim-Chunk $text $MaxOut
                            $head = $head + ('[PI:TRUNCATED total={0} returned={1} cap={2} epoch={3}]' -f `
                                $text.Length, $head.Length, $cap, $id)
                        }
                        # env.total is always the ORIGINAL output length, never
                        # the truncated head, so the host can prove completeness
                        if (Send-Res $id $head $false $out.ok 'exec' $out.err $out.meta ([int]$text.Length) $reqKey) {
                            Log ('RES ' + $id + ' out=' + $text.Length + ' sent=' + $head.Length + ' ms=' + $sw.ElapsedMilliseconds)
                        } else { Log ('RES ' + $id + ' clipboard write FAILED') }
                        try { $Host.UI.RawUI.WindowTitle = 'pi agent v4 | idle | reqs=' + $reqs } catch {}
                    }
                }
            }
        }
    } catch {
        # never clear the dedupe/cache tables on a transient error
        Log ('loop error: ' + $_.Exception.Message + ' @ ' + $_.InvocationInfo.PositionMessage)
    }
    Start-Sleep -Milliseconds 150
}
try { [void](ClipSet '#PI#bye#') } catch {}
Log 'agent exit'
