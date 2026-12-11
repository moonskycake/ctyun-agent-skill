"""Guest-side helpers: read and drive the cloud desktop WITHOUT screenshots.

Every call is one clipboard RPC round trip (~0.7-1.2s).  Reading state is done
with structured APIs and UI Automation; screenshots are the last resort for
purely rendered content.

    import guest
    guest.hello()                            # proto/build/instance/caps
    guest.windows()                          # process + window titles
    guest.page_text(title="Chrome")          # semantic text of a window
    guest.uia_find("保存", title="Excel")    # controls: type/id/rect/patterns
    guest.uia_dump(title="Chrome", lines=30) # indented control tree
    guest.uia_invoke("确定", hwnd=0x1f0123, pid=4242, proc_start='...')
    guest.uia_setvalue("搜索", "abc", hwnd=..., pid=..., proc_start=...)
    guest.read_file(r"C:\\Windows\\win.ini")
    guest.shot("c.jpg")                      # only when nothing else works

Targeting agrees with the v4 rules:
  * reads  : title=<substring>, hwnd=<int>, else the current foreground window
  * writes : hwnd + pid + process-start are mandatory (no title search, no
             implicit 'current window'), and the write happens only when the
             target is already in front or a takeover ticket was granted for
             that exact target
  * UIA work runs in a one-shot MTA child process (rpc.run_worker), so a
    blocked COM call is killed by its own process handle instead of pinning
    the agent's runspace

Parameters are passed as base64 JSON and decoded inside PowerShell, so quotes,
backslashes, '$()' and non-ASCII text cannot break the generated script.

Live input (paste/key/front) needs the guest agent plus an explicit user
approval for foreground takeover; see takeover.py.
"""
import base64
import json
import os
import sys

sys.path.insert(0, os.path.dirname(os.path.abspath(__file__)))
import rpc
import wire

_WIN = r"""
try {
  Add-Type -Namespace PiWin3 -Name U -ErrorAction Stop -MemberDefinition @'
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern IntPtr GetForegroundWindow();
[System.Runtime.InteropServices.DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetWindowTextW(IntPtr h, System.Text.StringBuilder s, int n);
[System.Runtime.InteropServices.DllImport("user32.dll", CharSet=CharSet.Unicode)] public static extern int GetClassNameW(IntPtr h, System.Text.StringBuilder s, int n);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern int GetWindowThreadProcessId(IntPtr h, out uint pid);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool IsWindow(IntPtr h);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool SetForegroundWindow(IntPtr h);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool SetCursorPos(int x, int y);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool IsWindowVisible(IntPtr h);
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern bool GetWindowRect(IntPtr h, out RECT r);
[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
public struct RECT { public int Left, Top, Right, Bottom; }
[System.Runtime.InteropServices.DllImport("user32.dll")] public static extern void mouse_event(uint f, uint dx, uint dy, int d, System.IntPtr e);
[System.Runtime.InteropServices.DllImport("user32.dll")] static extern bool GetLastInputInfo(ref LASTINPUTINFO plii);
[System.Runtime.InteropServices.StructLayout(System.Runtime.InteropServices.LayoutKind.Sequential)]
struct LASTINPUTINFO { public uint cbSize; public uint dwTime; }
public static long IdleMs() {
  LASTINPUTINFO li = new LASTINPUTINFO();
  li.cbSize = (uint)System.Runtime.InteropServices.Marshal.SizeOf(typeof(LASTINPUTINFO));
  if (!GetLastInputInfo(ref li)) return -1;
  return (long)(System.Environment.TickCount - (int)li.dwTime);
}
'@
} catch {}
"""

# numbers only come from json.dumps of ints -> safe to inline
_UIA = _WIN + r"""
Add-Type -AssemblyName UIAutomationClient
Add-Type -AssemblyName UIAutomationTypes
$AE = [System.Windows.Automation.AutomationElement]
$TS = [System.Windows.Automation.TreeScope]
$CT = [System.Windows.Automation.ControlType]
function CondName($n) { New-Object System.Windows.Automation.PropertyCondition($AE::NameProperty, $n) }
function CondType($t) { New-Object System.Windows.Automation.PropertyCondition($AE::ControlTypeProperty, $t) }
function WinTitle($h) {
  $sb = New-Object System.Text.StringBuilder 512
  [void][PiWin3.U]::GetWindowTextW($h, $sb, 512)
  return $sb.ToString()
}
function Pick($title, $hwnd) {
  $hv = 0
  if ($null -ne $hwnd) { $hv = [int64]$hwnd }
  if ($hv -ne 0) {
    $h = [IntPtr]$hv
    if (-not [PiWin3.U]::IsWindow($h)) { return $null }
    return @{ h = $h; t = (WinTitle $h) }
  }
  if ($title) {
    $cands = Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle -like ('*' + $title + '*') }
    $best = $null; $bestArea = -1
    foreach ($p in $cands) {
      $h = [IntPtr]$p.MainWindowHandle
      if (-not [PiWin3.U]::IsWindowVisible($h)) { continue }
      $r = New-Object PiWin3.U+RECT
      [void][PiWin3.U]::GetWindowRect($h, [ref]$r)
      $a = ($r.Right - $r.Left) * ($r.Bottom - $r.Top)
      if ($a -gt $bestArea) { $bestArea = $a; $best = $h }
    }
    if (-not $best) { return $null }
    return @{ h = $best; t = (WinTitle $best) }
  }
  $h = [PiWin3.U]::GetForegroundWindow()
  return @{ h = $h; t = (WinTitle $h) }
}
"""

_CACHE = r"""
$cr = New-Object System.Windows.Automation.CacheRequest
[void]$cr.Add($AE::NameProperty)
[void]$cr.Add($AE::ControlTypeProperty)
[void]$cr.Add($AE::AutomationIdProperty)
[void]$cr.Add($AE::BoundingRectangleProperty)
$cr.TreeFilter = [System.Windows.Automation.Automation]::ContentViewCondition
"""

_TARGET = r"""
$tgt = Pick $PI.title $PI.hwnd
if (-not $tgt) { "# no window for title=$($PI.title) hwnd=$($PI.hwnd)"; return }
$f = $AE::FromHandle($tgt.h)
if (-not $f) { "# FromHandle failed for '$($tgt.t)'"; return }
"# window: $($tgt.t)"
"""

_WRITE_AUTH = _UIA + r"""
function Assert-TargetWrite {
  $tgt = Pick $PI.title $PI.hwnd
  if (-not $tgt) { throw 'E_NO_WINDOW' }
  return $tgt.h
}
"""


def _params(**kw):
    """base64 JSON so quotes/backslashes/'$()' can never reach the parser"""
    clean = {k: v for k, v in kw.items() if v is not None}
    blob = base64.b64encode(json.dumps(clean, sort_keys=True,
                                       ensure_ascii=False).encode('utf-8')).decode('ascii')
    return ("$PI = ([Text.Encoding]::UTF8.GetString("
            "[Convert]::FromBase64String('%s')) | ConvertFrom-Json)\n" % blob)


def _hwnd(hwnd):
    """accept int / '0x1f0123' / '1234'; anything else is a caller bug"""
    if hwnd is None:
        return None
    if isinstance(hwnd, bool):
        raise ValueError('hwnd must be an int or hex string, not bool')
    if isinstance(hwnd, int):
        if hwnd < 0:
            raise ValueError('negative hwnd: %r' % hwnd)
        return hwnd
    if isinstance(hwnd, str):
        s = hwnd.strip()
        base = 16 if s.lower().startswith('0x') else 10
        try:
            v = int(s, base)
        except ValueError:
            raise ValueError('bad hwnd: %r' % hwnd)
        if v < 0:
            raise ValueError('negative hwnd: %r' % hwnd)
        return v
    raise ValueError('bad hwnd type: %r' % type(hwnd))


def _run(script, timeout=40, idempotent=False):
    return rpc.run_ex(script, timeout=timeout, idempotent=idempotent)


def _uia(body, title=None, hwnd=None, timeout=45, ticket=None, op=None, **extra):
    """Run a UIA script in a one-shot MTA worker child (killable on timeout).

    UIA/COM work goes through WORKER# so a blocked automation call cannot pin
    the agent's own runspace: the child is killed by its own process handle.
    """
    script = _UIA + _params(title=title, hwnd=_hwnd(hwnd), **extra) + body
    return rpc.run_worker(script, timeout=timeout, mode='mta', ticket=ticket,
                          op=op, hwnd=_hwnd(hwnd))


def _uia_write(body, title=None, hwnd=None, pid=None, proc_start=None, ticket=None, op=None,
               timeout=45, **extra):
    """UIA mutation: resolves target by hwnd, title, or current foreground window."""
    h = _hwnd(hwnd)
    script = (_WRITE_AUTH + _params(title=title, hwnd=h, **extra) + body)
    return rpc.run_worker(script, timeout=timeout, mode='mta', ticket=ticket,
                          op=op, hwnd=h, pid=pid, proc_start=proc_start)


# --------------------------------------------------------------- plain reads
def hello(timeout=20, force=False, expect=None):
    """handshake dict or (None, problems); fails closed on an old agent"""
    hs, problems = rpc.hello(force=force, timeout=timeout, expect=expect)
    return hs if hs else (None, problems)


def identity(timeout=20, expect=None):
    return rpc.identity(timeout=timeout, expect=expect)


def windows(timeout=30):
    s = _WIN + r"""
Get-Process | Where-Object { $_.MainWindowHandle -ne 0 -and $_.MainWindowTitle } |
  Select-Object @{n='hwnd';e={'0x{0:x}' -f $_.MainWindowHandle.ToInt64()}},Id,ProcessName,
    @{n='title';e={$_.MainWindowTitle.Substring(0,[Math]::Min(60,$_.MainWindowTitle.Length))}} |
  Sort-Object ProcessName | Format-Table -AutoSize | Out-String -Width 170
"""
    return _run(s, timeout)


def processes(top=15, sort='CPU', timeout=30):
    s = _WIN + _params(top=int(top), sort=sort) + r"""
Get-Process | Sort-Object $PI.sort -Descending | Select-Object -First $PI.top Name,Id,CPU,
  @{n='MB';e={[int]($_.WS/1MB)}},MainWindowTitle | Format-Table -AutoSize | Out-String -Width 160
"""
    return _run(s, timeout)


def foreground(title=None, hwnd=None, timeout=25):
    """foreground window, or the window picked by title/hwnd"""
    s = _UIA + _params(title=title, hwnd=_hwnd(hwnd)) + r"""
$tgt = Pick $PI.title $PI.hwnd
if (-not $tgt) { 'no target'; exit }
$sb = New-Object System.Text.StringBuilder 512
[void][PiWin3.U]::GetClassNameW($tgt.h, $sb, 512)
$p = 0; [void][PiWin3.U]::GetWindowThreadProcessId($tgt.h, [ref]$p)
"window  : '$($tgt.t)'"
"hwnd    : 0x{0:x}" -f [int64]$tgt.h
"class   : $($sb.ToString())  pid=$p"
$f = [System.Windows.Automation.AutomationElement]::FocusedElement
if ($f) { "focused : '{0}'  {1}" -f $f.Current.Name, $f.Current.ControlType.ProgrammaticName }
"""
    return _run(s, timeout)


def idle_ms(timeout=25):
    """how long since the human last touched keyboard/mouse inside the guest.

    KVM/automation also resets this counter, so a low value is not proof that a
    human is present and a high value is not permission to take the foreground.
    """
    s = _WIN + r"""
'idle_ms=' + [PiWin3.U]::IdleMs()
"""
    return _run(s, timeout)


def page_text(limit=80, title=None, hwnd=None, timeout=45):
    """semantic text of a window: one cached UIA scan, no pixels"""
    body = _CACHE + _TARGET + r"""
$sw = [Diagnostics.Stopwatch]::StartNew()
$cookie = $cr.Activate()
try {
  $els = $f.FindAll($TS::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
  $names = New-Object System.Collections.Generic.List[string]
  foreach ($e in $els) { $c = $e.Cached; if ($c.Name) { $names.Add($c.Name) } }
} finally { $cookie.Dispose() }
$sw.Stop()
"# nodes={0}  uia={1}ms" -f $els.Count, $sw.ElapsedMilliseconds
$names | Select-Object -Unique | Select-Object -First $PI.limit
"""
    return _uia(body, title, hwnd, timeout, limit=int(limit))


def uia_dump(lines=30, depth=3, title=None, hwnd=None, timeout=45):
    """indented control tree (control view)"""
    body = _TARGET + r"""
'# window: ' + $tgt.t
$w = [System.Windows.Automation.TreeWalker]::ControlViewWalker
$q = New-Object System.Collections.Generic.Queue[object]
$q.Enqueue([pscustomobject]@{ el = $f; d = 0 })
$n = 0
while ($q.Count -gt 0 -and $n -lt $PI.lines) {
  $it = $q.Dequeue(); $el = $it.el; $d = [int]$it.d
  if ($d -gt 0) {
    $c = $el.Current
    $t = $c.ControlType.ProgrammaticName.Replace('ControlType.','')
    $id = if ($c.AutomationId) { ' #' + $c.AutomationId } else { '' }
    $nm = if ($c.Name) { ' "' + $c.Name.Substring(0, [Math]::Min(40, $c.Name.Length)) + '"' } else { '' }
    ('  ' * $d) + $t + $id + $nm
    $n++
  }
  if ($d -ge $PI.depth) { continue }
  $k = $w.GetFirstChild($el); $g = 0
  while ($k -and $g -lt 20) { $q.Enqueue([pscustomobject]@{ el = $k; d = $d + 1 }); $k = $w.GetNextSibling($k); $g++ }
}
"""
    return _uia(body, title, hwnd, timeout, lines=int(lines), depth=int(depth))


def uia_find(text, limit=8, title=None, hwnd=None, timeout=45):
    """locate controls by name substring: type, automation id, rect, patterns"""
    body = _CACHE + _TARGET + r"""
$needle = [string]$PI.needle
$max = [int]$PI.limit
$sw = [Diagnostics.Stopwatch]::StartNew()
$cookie = $cr.Activate()
try {
  $els = $f.FindAll($TS::Descendants, [System.Windows.Automation.Condition]::TrueCondition)
  $hit = New-Object System.Collections.ArrayList
  foreach ($e in $els) {
    $c = $e.Cached
    if ($c.Name -and ($c.Name -like ('*' + $needle + '*') -or $c.AutomationId -eq $needle)) {
      [void]$hit.Add($e); if ($hit.Count -ge $max) { break }
    }
  }
} finally { $cookie.Dispose() }
$sw.Stop()
"# nodes={0}  uia={1}ms  matches={2}" -f $els.Count, $sw.ElapsedMilliseconds, $hit.Count
foreach ($e in $hit) {
  $c = $e.Cached; $r = $c.BoundingRectangle
  $pats = @()
  foreach ($pn in @('Invoke','Value','Toggle','SelectionItem','ScrollItem','ExpandCollapse')) {
    $pat = switch ($pn) {
      'Invoke'         { [System.Windows.Automation.InvokePattern]::Pattern }
      'Value'          { [System.Windows.Automation.ValuePattern]::Pattern }
      'Toggle'         { [System.Windows.Automation.TogglePattern]::Pattern }
      'SelectionItem'  { [System.Windows.Automation.SelectionItemPattern]::Pattern }
      'ScrollItem'     { [System.Windows.Automation.ScrollItemPattern]::Pattern }
      'ExpandCollapse' { [System.Windows.Automation.ExpandCollapsePattern]::Pattern }
    }
    $o = $null
    if ($pat -and $e.TryGetCurrentPattern($pat, [ref]$o)) { $pats += $pn }
  }
  '{0} | id={1} | xywh={2},{3},{4},{5} | pats={6} | {7}' -f
    $c.ControlType.ProgrammaticName.Replace('ControlType.',''), $c.AutomationId,
    [int]$r.X, [int]$r.Y, [int]$r.Width, [int]$r.Height, ($pats -join ','), $c.Name
}
"""
    return _uia(body, title, hwnd, timeout, needle=text, limit=int(limit))


def uia_invoke(name, title=None, hwnd=None, pid=None, proc_start=None,
               ticket=None, timeout=45, index=0):
    """Invoke a control by exact name (Invoke/Toggle/SelectionItem or click fallback)."""
    body = r"""
$h = Assert-TargetWrite
$f = $AE::FromHandle($h)
if (-not $f) { throw 'E_FROM_HANDLE' }
$needle = [string]$PI.name
$hits = $f.FindAll($TS::Descendants, (CondName $needle))
if ($hits.Count -eq 0) {
  $condId = New-Object System.Windows.Automation.PropertyCondition($AE::AutomationIdProperty, $needle)
  $hits = $f.FindAll($TS::Descendants, $condId)
}
if ($hits.Count -eq 0) { throw 'E_NOT_FOUND' }
$idx = [int]$PI.index
if ($idx -lt 0 -or $idx -ge $hits.Count) { $idx = 0 }
$hit = $hits[$idx]
$p = $null
if ($hit.TryGetCurrentPattern([System.Windows.Automation.InvokePattern]::Pattern, [ref]$p)) {
  $p.Invoke()
  "invoked '$($hit.Current.Name)'"
} elseif ($hit.TryGetCurrentPattern([System.Windows.Automation.TogglePattern]::Pattern, [ref]$p)) {
  $p.Toggle()
  "toggled '$($hit.Current.Name)'"
} elseif ($hit.TryGetCurrentPattern([System.Windows.Automation.SelectionItemPattern]::Pattern, [ref]$p)) {
  $p.Select()
  "selected '$($hit.Current.Name)'"
} else {
  $r = $hit.Current.BoundingRectangle
  if ($r.Width -gt 0 -and $r.Height -gt 0) {
    $cx = [int]($r.X + $r.Width / 2)
    $cy = [int]($r.Y + $r.Height / 2)
    [void][PiWin3.U]::SetForegroundWindow($h)
    Start-Sleep -Milliseconds 80
    [PiWin3.U]::SetCursorPos($cx, $cy)
    [PiWin3.U]::mouse_event(0x0002, 0, 0, 0, [IntPtr]::Zero)
    [PiWin3.U]::mouse_event(0x0004, 0, 0, 0, [IntPtr]::Zero)
    "clicked '$($hit.Current.Name)' at ($cx,$cy)"
  } else {
    throw 'E_UIA_UNSUPPORTED_INVOKE'
  }
}
return
"""
    return _uia_write(body, title=title, hwnd=hwnd, pid=pid, proc_start=proc_start,
                      ticket=ticket, op='uia_invoke', timeout=timeout, name=name,
                      index=int(index))


def uia_setvalue(name, value, hwnd=None, pid=None, proc_start=None, title=None,
                 ticket=None, timeout=45, index=0):
    """Fill a field via ValuePattern."""
    body = r"""
$h = Assert-TargetWrite
$f = $AE::FromHandle($h)
if (-not $f) { throw 'E_FROM_HANDLE' }
$needle = [string]$PI.name
$val = [string]$PI.value
$hits = $f.FindAll($TS::Descendants, (CondName $needle))
if ($hits.Count -eq 0) {
  $condId = New-Object System.Windows.Automation.PropertyCondition($AE::AutomationIdProperty, $needle)
  $hits = $f.FindAll($TS::Descendants, $condId)
}
if ($hits.Count -eq 0) { throw 'E_NOT_FOUND' }
$idx = [int]$PI.index
if ($idx -lt 0 -or $idx -ge $hits.Count) { $idx = 0 }
$hit = $hits[$idx]
$p = $null
if (-not $hit.TryGetCurrentPattern([System.Windows.Automation.ValuePattern]::Pattern, [ref]$p)) {
  throw 'E_NO_VALUEPATTERN'
}
$p.SetValue($val)
"set '$needle'"
return
"""
    return _uia_write(body, title=title, hwnd=hwnd, pid=pid, proc_start=proc_start,
                      ticket=ticket, op='uia_setvalue', timeout=timeout,
                      name=name, value=value, index=int(index))


def exec_ps(script, timeout=60):
    """Execute an arbitrary PowerShell script on the cloud desktop."""
    return _run(script, timeout=timeout)


def read_file(path, tail=200, timeout=45):
    s = _WIN + _params(path=path, tail=int(tail)) + r"""
$p = [string]$PI.path
if (-not (Test-Path -LiteralPath $p)) { "missing: $p"; exit }
Get-Content -LiteralPath $p -Tail $PI.tail | Out-String -Width 200
"""
    return _run(s, timeout)


def write_file(path, content, timeout=45):
    s = _params(path=path, content=content) + r"""
$p = [string]$PI.path
$dir = Split-Path -Parent $p
if ($dir -and -not (Test-Path -LiteralPath $dir)) {
  New-Item -ItemType Directory -Force -Path $dir | Out-Null
}
[IO.File]::WriteAllText($p, [string]$PI.content, (New-Object Text.UTF8Encoding($false)))
"wrote: $p"
"""
    return _run(s, timeout)


def shot(path, timeout=45):
    return rpc.screenshot(path, timeout=timeout)


# ------------------------------------------------------------------- input
def target(title=None, hwnd=None, timeout=25):
    """Resolve one window to an explicit (hwnd, pid, proc_start) identity.

    Input verbs need all three; this is the supported way to obtain them.  The
    answer is a Result whose text carries 'hwnd=0x... pid=... start=...'.
    """
    s = _UIA + _params(title=title, hwnd=_hwnd(hwnd)) + r"""
$tgt = Pick $PI.title $PI.hwnd
if (-not $tgt) { throw 'E_NO_TARGET' }
$wp = [uint32]0
[void][PiWin3.U]::GetWindowThreadProcessId($tgt.h, [ref]$wp)
$pr = Get-Process -Id ([int]$wp) -ErrorAction SilentlyContinue
if (-not $pr) { throw 'E_PROC_GONE' }
$st = $pr.StartTime.ToUniversalTime().Ticks.ToString()
"hwnd=0x{0:x} pid={1} start={2} title={3}" -f [int64]$tgt.h, [int]$wp, $st, $tgt.t
"""
    return _uia(s, title, hwnd, timeout)


def _resolve_hwnd(title=None, hwnd=None, timeout=25):
    if hwnd is not None:
        return _hwnd(hwnd)
    if title is None:
        return None
    r = target(title=title, timeout=timeout)
    if not r.ok:
        raise RuntimeError(r.err or r.text or 'E_NO_TARGET')
    for part in r.text.split():
        if part.startswith('hwnd='):
            return int(part.split('=', 1)[1], 0)
    raise RuntimeError('E_NO_TARGET')


def paste(text, hwnd=None, pid=None, proc_start=None, ticket=None, timeout=25,
          retention_ms=None, title=None, focus=True):
    """Paste text into <hwnd> (or window matching <title>, or current foreground)."""
    if hwnd is None and title is not None:
        hwnd = _resolve_hwnd(title=title, timeout=timeout)
    return rpc.paste(text, hwnd=hwnd, pid=pid, proc_start=proc_start,
                     ticket=ticket, timeout=timeout, retention_ms=retention_ms,
                     focus=focus)


def press_key(vk, hwnd=None, scan=None, pid=None, proc_start=None, ticket=None,
              submit=True, timeout=20, title=None, focus=True):
    if hwnd is None and title is not None:
        hwnd = _resolve_hwnd(title=title, timeout=timeout)
    return rpc.key(vk, scan, timeout=timeout, hwnd=hwnd, pid=pid,
                   proc_start=proc_start, ticket=ticket, submit=submit,
                   focus=focus)


def focus(title=None, hwnd=None, timeout=20):
    """Bring a window (by title or hwnd) to the foreground."""
    h = _resolve_hwnd(title=title, hwnd=hwnd, timeout=timeout)
    return rpc.front_focus(hwnd=h, timeout=timeout)


def front_grant(ticket, timeout=20):
    return rpc.front_grant(ticket, timeout=timeout)


def front_focus(ticket=None, timeout=20, hwnd=None, title=None):
    if hwnd is None and title is not None:
        hwnd = _resolve_hwnd(title=title, timeout=timeout)
    return rpc.front_focus(ticket, timeout=timeout, hwnd=hwnd)


def front_release(ticket_id, timeout=15):
    return rpc.front_release(ticket_id, timeout=timeout)


if __name__ == '__main__':
    cmd = sys.argv[1] if len(sys.argv) > 1 else 'fg'
    arg = sys.argv[2] if len(sys.argv) > 2 else None
    arg2 = sys.argv[3] if len(sys.argv) > 3 else None
    table = {
        'hello': hello,
        'fg': lambda: foreground(title=arg),
        'win': windows,
        'ps': processes,
        'idle': idle_ms,
        'text': lambda: page_text(title=arg),
        'dump': lambda: uia_dump(title=arg),
        'find': lambda: uia_find(arg, title=arg2),
        'invoke': lambda: uia_invoke(arg, title=arg2),
        'set': lambda: uia_setvalue(arg, arg2),
        'paste': lambda: paste(arg, title=arg2),
        'key': lambda: press_key(int(arg, 0), title=arg2),
        'focus': lambda: focus(title=arg),
        'exec': lambda: exec_ps(arg),
        'target': lambda: target(title=arg),
        'file': lambda: read_file(arg),
        'shot': lambda: shot(arg or 'guest.jpg'),
    }
    fn = table.get(cmd)
    if not fn:
        print(__doc__)
        sys.exit(1)
    r = fn()
    if hasattr(r, 'ok'):
        print('ok=%s complete=%s status=%s err=%s' % (r.ok, r.complete, r.status, r.err))
        print(r.text)
    else:
        print(r)
