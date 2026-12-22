'use strict'
const { app, BrowserWindow, dialog, Menu, screen } = require('electron')
const fs = require('node:fs')
const path = require('node:path')
const { pathToFileURL } = require('node:url')
const { Engine } = require('./engine.cjs')

const page = path.join(__dirname, 'index.html')
const pageURL = pathToFileURL(page).href
const appId = 'RuoCun.Desktop'
const icon = path.join(__dirname, 'assets', 'ruocun.ico')
const profile = path.join(process.env.LOCALAPPDATA || app.getPath('appData'), 'RuoCunDesktop')
fs.mkdirSync(profile, { recursive: true })
app.setPath('userData', profile)
app.setPath('sessionData', profile)
app.setName('若存')
app.setAppUserModelId(appId)
const engine = new Engine(profile)

async function createWindow() {
  Menu.setApplicationMenu(null)
  const arg = process.argv.indexOf('--project')
  if (arg >= 0)
    try {
      engine.register(process.argv[arg + 1])
    } catch {
      dialog.showErrorBox('若存', '项目目录无效，请在窗口中重新选择。')
    }
  const { width, height } = screen.getPrimaryDisplay().workAreaSize
  // Windows 将构造时的尺寸用作还原尺寸，即便首次显示时已最大化。
  const minWidth = Math.min(width, 780)
  const minHeight = Math.min(height, 520)
  const win = new BrowserWindow({
    title: '若存',
    icon,
    width: Math.max(minWidth, Math.min(width - 80, 1440)),
    height: Math.max(minHeight, Math.min(height - 80, 940)),
    minWidth,
    minHeight,
    center: true,
    show: false,
    frame: false,
    backgroundColor: '#ffffff',
    webPreferences: {
      preload: path.join(__dirname, 'preload.cjs'),
      contextIsolation: true,
      sandbox: true,
      nodeIntegration: false,
      webviewTag: false,
      devTools: false,
    },
  })
  if (process.platform === 'win32') {
    // 从任务栏固定或重开窗口时也指向若存，避免启动空的 Electron。
    win.setAppDetails({
      appId,
      appIconPath: icon,
      relaunchCommand: app.isPackaged ? `"${process.execPath}"` : `"${process.execPath}" "${__filename}"`,
      relaunchDisplayName: '若存桌面版',
    })
  }
  let closing = false,
    confirmed = false
  const web = win.webContents
  web.setWindowOpenHandler(() => ({ action: 'deny' }))
  web.on('will-frame-navigate', (e) => e.preventDefault())
  web.session.on('will-download', (e) => e.preventDefault())
  web.session.setPermissionRequestHandler((sender, p, done) =>
    done(sender === web && p === 'clipboard-sanitized-write'),
  )
  web.session.webRequest.onBeforeRequest(({ url }, done) => done({ cancel: url !== pageURL }))
  function local(event) {
    const from = event.senderFrame
    return from && from === web.mainFrame && from.url === pageURL
  }
  const reportMaximized = () => web.send('ruocun:maximized', win.isMaximized())
  win.on('maximize', reportMaximized)
  win.on('unmaximize', reportMaximized)
  win.on('restore', reportMaximized)
  web.ipc.on('ruocun:window', (event, action) => {
    if (!local(event)) return
    if (action === 'minimize') win.minimize()
    else if (action === 'toggleMaximize') win.isMaximized() ? win.unmaximize() : win.maximize()
    else if (action === 'close') win.close()
    else if (action === 'state') reportMaximized()
  })
  function handle(name, fn) {
    web.ipc.handle('ruocun:' + name, (event, ...args) => {
    if (!local(event) || (closing && ['choose', 'open', 'command', 'sandbox'].includes(name)))
        throw Error('当前窗口不可用。')
      return fn(...args)
    })
  }
  handle('projects', () => engine.roots)
  handle('sandbox', (cwd, enabled) => engine.run(() => engine.sandbox(cwd, enabled)))
  handle('choose', async () => {
    const { canceled, filePaths } = await dialog.showOpenDialog(win, {
      title: '选择若存项目',
      properties: ['openDirectory'],
    })
    if (canceled) return null
    return engine.register(filePaths[0])
  })
  handle('history', (cwd, id) => engine.history(cwd, id))
  handle('progress', (cwd, id, inputIds) => engine.progress(cwd, id, inputIds))
  handle('open', (cwd, id, firstId, learning) =>
    engine.run(() => engine.open(cwd, id, firstId, learning !== false)),
  )
  handle('snapshot', () => engine.snapshot())
  handle('messages', (before) => {
    if (!Number.isSafeInteger(before) || before < 0) throw Error('无效的消息页。')
    return engine.read('/messages?before=' + before)
  })
  handle('command', (cmd) => engine.run(() => engine.command(cmd)))
  handle('changes', () => engine.read('/changes'))

  function confirmStop(status) {
    return new Promise((resolve) => {
      const requestId = require('node:crypto').randomUUID()
      const cancel = () => finish(false)
      function finish(stop) {
        web.ipc.removeListener('ruocun:close-choice', choose)
        web.removeListener('render-process-gone', cancel)
        web.removeListener('did-start-loading', cancel)
        resolve(stop)
      }
      function choose(event, id, stop) {
        if (local(event) && id === requestId) finish(stop === true)
      }
      web.ipc.on('ruocun:close-choice', choose)
      web.once('render-process-gone', cancel)
      web.once('did-start-loading', cancel)
      web.send('ruocun:confirm-stop', requestId, status.phase === 'unknown', status.canAbandon === true)
    })
  }
  // 判断是否还在执行必须查询真实引擎，不能依赖当前显示的页面。
  win.on('close', async (event) => {
    if (confirmed) return
    event.preventDefault()
    if (closing) return
    closing = true
    try {
      await engine.run(async () => {
        if (!engine.session) return
        const live = engine.session.ended ? null : await engine.snapshot()
        const busy = Boolean(live?.desktop.busy || live?.attention)
        if (busy && !(await confirmStop(live.desktop))) return
        await engine.release(busy, live?.desktop.phase === 'unknown')
      })
      if (!engine.session) {
        confirmed = true
        win.close()
      }
    } catch (err) {
      const ended = Boolean(engine.session?.ended)
      await dialog.showMessageBox(win, {
        type: 'warning',
        title: '若存',
        message: '未能确认任务已结束',
        detail: err.message,
        buttons: [ended ? '关闭窗口并保留恢复记录' : '返回窗口核对状态'],
      })
      if (ended) {
        confirmed = true
        win.close()
      }
    } finally {
      closing = false
    }
  })
  win.once('ready-to-show', () => {
    if (width <= 1440 || height <= 940) win.maximize()
    win.show()
  })
  await win.loadFile(page)
}
if (!app.requestSingleInstanceLock()) app.quit()
else {
  app.on('second-instance', () => {
    const [win] = BrowserWindow.getAllWindows()
    if (win) {
      if (win.isMinimized()) win.restore()
      win.show()
      win.focus()
    }
  })
  app.on('window-all-closed', () => app.quit())
  app
    .whenReady()
    .then(createWindow)
    .catch(() => {
      dialog.showErrorBox('若存', '无法加载桌面资源，请先完成桌面构建。')
      app.exit(1)
    })
}
