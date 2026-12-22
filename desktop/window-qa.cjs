'use strict'
// 仅供 qa.cjs --window 在临时工作区调用。CDP 点击会绕过 Windows 标题栏命中测试。
const { execFileSync } = require('node:child_process')
const assert = require('node:assert/strict')
const path = require('node:path')
const { setTimeout: delay } = require('node:timers/promises')

const mouse = String.raw`
import ctypes, sys, time
import win32api as api, win32gui as gui, win32con as con, win32process
ctypes.windll.user32.SetThreadDpiAwarenessContext(ctypes.c_void_p(-4))
pid, hwnd, x, y = map(int, sys.argv[1:])
target = gui.ClientToScreen(hwnd, (x, y))
def guard():
    hit = gui.WindowFromPoint(target)
    if (not hit
            or gui.GetAncestor(hit, con.GA_ROOT) != hwnd
            or win32process.GetWindowThreadProcessId(hwnd)[1] != pid
            or any(api.GetAsyncKeyState(k) < 0 for k in (con.VK_LBUTTON, con.VK_RBUTTON))):
        raise RuntimeError('Test window is not the active mouse target')
    if gui.GetForegroundWindow() != hwnd:
        # The target can be visible but inactive on startup and after minimize.
        class Info(ctypes.Structure):
            _fields_ = [('size',ctypes.c_uint), ('flags',ctypes.c_uint),
                        ('windows',ctypes.c_void_p * 6), ('caret', ctypes.c_long * 4)]
        info = Info(ctypes.sizeof(Info))
        if not ctypes.windll.user32.GetGUIThreadInfo(0, ctypes.byref(info)) or info.windows[2]:
            raise RuntimeError('Mouse capture outside the test window')
def still():
    for _ in range(15):
        pos = api.GetCursorPos()
        time.sleep(.4)
        if api.GetCursorPos() == pos:
            return pos
    raise RuntimeError('Mouse is in use')
old = still()
if win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
    raise RuntimeError('Unexpected window')
# 新窗口或确认框关闭后可能退到后台。只恢复经过 PID 核验的测试窗口，不重放点击。
for _ in range(3):
    hit = gui.WindowFromPoint(target)
    if hit and gui.GetAncestor(hit, con.GA_ROOT) == hwnd:
        break
    if ctypes.windll.user32.IsZoomed(hwnd) or win32process.GetWindowThreadProcessId(hwnd)[1] != pid:
        break
    if api.GetCursorPos() != old:
        old = still()
    gui.ShowWindow(hwnd, con.SW_MINIMIZE)
    time.sleep(.2)
    gui.ShowWindow(hwnd, con.SW_RESTORE)
    time.sleep(.35)
    if gui.ClientToScreen(hwnd, (x, y)) != target:
        raise RuntimeError('Test window moved')
point = (target[0] & 0xffff) | ((target[1] & 0xffff) << 16)
if gui.SendMessage(hwnd, con.WM_NCHITTEST, 0, point) != con.HTCLIENT:
    raise RuntimeError('Native hit test did not reach client area')
for _ in range(40):
    hit = gui.WindowFromPoint(target)
    if hit and gui.GetAncestor(hit, con.GA_ROOT) == hwnd:
        break
    time.sleep(.05)
if api.GetCursorPos() != old:
    old = still()
guard()
try:
    api.SetCursorPos(target)
    time.sleep(.04)
    guard()
    if api.GetCursorPos() != target:
        raise RuntimeError('Mouse moved during test')
    api.mouse_event(con.MOUSEEVENTF_LEFTDOWN, 0, 0)
    api.mouse_event(con.MOUSEEVENTF_LEFTUP, 0, 0)
    time.sleep(.08)
finally:
    if api.GetCursorPos() == target:
        api.SetCursorPos(old)
`

module.exports = async function windowQA(app, env, button, exit, busy) {
  const state = () =>
    app.evaluate(({ app, BrowserWindow }) => {
      const [win] = BrowserWindow.getAllWindows()
      return {
        pid: process.pid,
        profile: app.getPath('userData'),
        hwnd: win.getNativeWindowHandle().readUInt32LE(),
        minimized: win.isMinimized(),
        maximized: win.isMaximized(),
        ...win.getBounds(),
      }
    })
  const click = async (locator) => {
    await locator.waitFor()
    const { x, y } = await locator.evaluate((el) => {
      const r = el.getBoundingClientRect()
      return {
        x: Math.round((r.x + r.width / 2) * devicePixelRatio),
        y: Math.round((r.y + r.height / 2) * devicePixelRatio),
      }
    })
    const { profile, pid, hwnd } = await state()
    assert.equal(profile, path.join(env.LOCALAPPDATA, 'RuoCunDesktop'))
    execFileSync(env.RUOCUN_PYTHON, ['-I', '-X', 'utf8', '-c', mouse, pid, hwnd, x, y], {
      env,
      windowsHide: true,
    })
  }
  async function expectWindow(check, action) {
    for (let n = 0; n < 40; ++n) {
      await delay(80)
      const status = await state()
      if (check(status)) {
        console.log(action, status.width, status.height)
        return status
      }
    }
    assert.fail('Windows 原生点击未生效 · ' + action)
  }
  await app.evaluate(({ BrowserWindow }) => {
    const [win] = BrowserWindow.getAllWindows()
    win.show()
    win.moveTop()
    win.focus()
  })
  await delay(500)
  const start = await state()
  await click(button('最小化'))
  await expectWindow((s) => s.minimized, '最小化')
  await app.evaluate(({ BrowserWindow }) => {
    const [win] = BrowserWindow.getAllWindows()
    win.restore()
    win.focus()
  })
  await expectWindow((s) => !s.minimized && s.maximized === start.maximized, '从任务栏恢复')
  for (const maximized of [!start.maximized, start.maximized]) {
    const action = maximized ? '最大化' : '还原'
    await click(button(action))
    const next = await expectWindow((s) => s.maximized === maximized, action)
    if (maximized !== start.maximized) assert.ok(next.width !== start.width || next.height !== start.height)
    await button(maximized ? '还原' : '最大化').waitFor()
  }
  if (busy) {
    await click(button('关闭窗口'))
    await button('继续任务').click()
    await button('继续任务').waitFor({ state: 'hidden' })
    await button('允许本次').waitFor()
    await delay(500)
  }
  await exit(busy, () => click(button('关闭窗口')))
  console.log(busy ? '审查视图 · 继续任务及停止并退出通过' : '对话视图 · 空闲关闭通过')
}
