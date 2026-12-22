'use strict'
const fs = require('node:fs')
const path = require('node:path')
const { spawn, execFile } = require('node:child_process')
const { promisify } = require('node:util')
const http = require('node:http')
const { randomUUID } = require('node:crypto')
const { setTimeout: delay } = require('node:timers/promises')
const { app } = require('electron')
const { version } = require('./package.json')

const home = path.join(process.env.USERPROFILE, 'Apps', 'RuoCun')
// 便携版只使用随包解释器，缺失时不能意外启动另一套若存。
const python = app.isPackaged
  ? path.join(path.dirname(process.execPath), 'runtime', 'python.exe')
  : process.env.RUOCUN_PYTHON || path.join(home, `venv-windows-v${version}`, 'Scripts', 'python.exe')
const entry = ['-I', '-X', 'utf8', path.join(__dirname, 'entry.py')]
const validID = (id) => typeof id === 'string' && /^[\w-]{1,100}$/.test(id)
const same = (a, b) =>
  typeof a === 'string' &&
  typeof b === 'string' &&
  path.normalize(a).toLowerCase() === path.normalize(b).toLowerCase()
const versionError = `未找到兼容的若存 v${version} 运行环境。` +
  (app.isPackaged ? '请将同一版便携包完整解压到新目录。' : '请核对终端版本和 RUOCUN_PYTHON。')
const terminal = app.isPackaged ? '「若存终端.cmd」' : '终端'
const disconnected = '与若存的连接中断。请核对原会话状态，未自动重发操作。'
const mismatch = '当前实例或会话已变化，请刷新后核对。'
const unresolved = '尚未确认受管任务和会话的收尾结果。请保留现场，在终端核对恢复记录。'
const busyError = '还有任务正在运行或等待确认，请先返回该会话。'
const sandboxError = '沙箱不可用，已阻止发送。请重新检测或明确关闭沙箱。'
const projectKey = (cwd) => path.normalize(cwd).toLowerCase()
function launchEnv() {
  // 保持和终端相同的工具搜索目录及用户配置，不向工具复制 Electron 内部选项。
  const env = { ...process.env }
  for (const k of Object.keys(env))
    if (
      /^(ELECTRON_|NODE_OPTIONS$|NODE_CHANNEL_|AGENT_DECK_HOME$|RUOCUN_DECK|RUOCUN_DESKTOP|RUOCUN_PYTHON$)/i.test(
        k,
      )
    )
      delete env[k]
  const mxc = path.join(home, 'dependencies', 'mxc', '1.1.0', 'bin', 'x64', 'wxc-exec.exe')
  if (!env.RUOCUN_MXC_EXEC && fs.existsSync(mxc)) env.RUOCUN_MXC_EXEC = mxc
  return {
    ...env,
    RUOCUN_LANG: 'zh',
    RUOCUN_DECK: '1',
    RUOCUN_AUTO_APPROVE: '',
    RUOCUN_TRUST: '0',
  }
}
function reason(stderr, code) {
  if (stderr.includes('desktop:version') || code === 'ENOENT') return versionError
  if (/授信|信任/.test(stderr)) return `项目尚未信任。请用${terminal}打开该项目，核对并确认项目配置。`
  if (code === 74 || /排队输入|未结束的等待|未决操作/.test(stderr))
    return `会话有未决操作，请先在${terminal}中用 /recovery 核对，原操作不会自动重放。`
  if (/账户|凭据|配置|keyRef/.test(stderr))
    return app.isPackaged
      ? '若存账户或配置不可用。请运行若存目录下的「首次配置.cmd」，按提示配置账户并验证连接。'
      : '若存账户或配置不可用。请先在终端完成账户配置并验证连接。'
  if (/活动所有者|占用/.test(stderr)) return '该会话已在其他窗口或终端中打开，请先在那里退出。'
  if (/不存在|不属于/.test(stderr)) return '找不到对应项目下的会话，请刷新列表。'
  return '若存启动失败。请核对本地运行环境、项目目录与会话版本。'
}

function request(instance, endpoint, command, timeout = 10000) {
  const record = instance.record
  if (!record || instance.ended) throw Error(instance.ended ? unresolved : disconnected)
  const body = command ? Buffer.from(JSON.stringify(command)) : null
  return new Promise((resolve, reject) => {
    const failed = () => reject(Error(disconnected))
    const req = http.request(
      {
        host: '127.0.0.1',
        port: record.port,
        path: endpoint,
        method: body ? 'POST' : 'GET',
        agent: false,
        headers: {
          Authorization: 'Bearer ' + record.token,
          ...(body ? { 'Content-Length': body.length, 'Content-Type': 'application/json' } : {}),
        },
        signal: AbortSignal.timeout(timeout),
      },
      (res) => {
        let bytes = 0
        const chunks = []
        res.on('error', failed)
        res.on('data', (chunk) => {
          bytes += chunk.length
          if (bytes > 32 * 1024 * 1024) res.destroy()
          else chunks.push(chunk)
        })
        res.on('end', () => {
          try {
            const data = JSON.parse(Buffer.concat(chunks).toString('utf8'))
            if (res.statusCode !== 200) {
              reject(Error(data.error || '若存拒绝了本次请求。'))
              return
            }
            if (
              !command &&
              (data.instanceId !== record.instanceId ||
                data.sessionId !== record.sessionId ||
                (data.cwd && !same(data.cwd, record.cwd)))
            )
              throw Error(mismatch)
            if (command && data.id !== command.id) throw Error(mismatch)
            resolve(data)
          } catch {
            reject(Error(mismatch))
          }
        })
      },
    )
    req.on('error', failed)
    req.end(body || undefined)
  })
}

class Engine {
  constructor(profile) {
    this.profile = profile
    this.session = null
    // 进展随桌面进程结束而清空。只保存引擎公开投影，工具正文仍需按当前权限读取。
    this.finished = new Map()
    this.tail = Promise.resolve()
    this.projectsFile = path.join(profile, 'projects.json')
    // 持久化用户要求隔离的项目，不持久化任何上次自检结果。
    this.sandboxFile = path.join(profile, 'sandbox.json')
    this.sandboxes = new Map()
    try {
      const roots = JSON.parse(fs.readFileSync(this.sandboxFile, 'utf8'))
      if (!Array.isArray(roots) || !roots.every((root) => typeof root === 'string' && path.isAbsolute(root)))
        throw Error('无效的沙箱设置')
      for (const root of roots) this.sandboxes.set(projectKey(root), { state: 'unchecked' })
    } catch (e) {
      if (e.code !== 'ENOENT')
        this.sandboxReadError =
          '无法读取沙箱设置，已阻止发送。请检查桌面配置目录中的 sandbox.json 并重启若存。'
    }
    this.roots = []
    try {
      const rows = JSON.parse(fs.readFileSync(this.projectsFile, 'utf8'))
      if (Array.isArray(rows)) this.roots = rows.filter((s) => typeof s === 'string' && path.isAbsolute(s))
    } catch {
      /* 首次打开还没有项目。 */
    }
  }
  run(f) {
    // 选择执行会话、提交与关闭串行化。轮询和只读预览不占有执行权。
    const result = this.tail.then(f)
    this.tail = result.catch(() => {})
    return result
  }
  register(cwd) {
    if (!cwd || !path.isAbsolute(cwd)) throw Error('请选择绝对目录。')
    const root = fs.realpathSync.native(cwd)
    if (!fs.statSync(root).isDirectory()) throw Error('请选择项目目录。')
    this.roots = [root, ...this.roots.filter((r) => !same(r, root))]
    fs.writeFileSync(this.projectsFile, JSON.stringify(this.roots))
    return root
  }
  validateRoot(cwd) {
    if (!this.roots.includes(cwd) || !fs.existsSync(cwd) || !same(fs.realpathSync.native(cwd), cwd))
      throw Error('目录可能已移动，请重新选择项目。')
  }
  validate(cwd, id) {
    this.validateRoot(cwd)
    if (id != null && (!validID(id) || id.startsWith('-') || id === 'latest')) throw Error('会话标识无效。')
    if (!path.isAbsolute(python) || !fs.existsSync(python)) throw Error(versionError)
  }
  sandboxEnabled(cwd) {
    const choice = this.sandboxes.get(projectKey(cwd))
    if (this.sandboxReadError || (choice && choice.state !== 'on')) throw Error(sandboxError)
    return !!choice
  }
  saveSandbox(key, enabled) {
    const keys = new Set(this.sandboxes.keys())
    if (enabled) keys.add(key)
    else keys.delete(key)
    const temporary = this.sandboxFile + '.tmp'
    try {
      fs.writeFileSync(temporary, JSON.stringify([...keys]))
      fs.renameSync(temporary, this.sandboxFile)
    } catch {
      throw Error('无法保存沙箱选择，重启后将沿用上次保存的设置。请检查桌面配置目录的写入权限。')
    }
  }
  async sandbox(cwd, enabled) {
    // 读取项目偏好无需 Python。缺失解释器时要保留原本的启动诊断。
    this.validateRoot(cwd)
    if (this.sandboxReadError)
      return { state: 'unavailable', detail: this.sandboxReadError, configError: true }
    const key = projectKey(cwd)
    const previous = this.sandboxes.get(key)
    if (enabled === undefined) {
      if (!previous) return { state: 'host' }
      if (previous.state !== 'unchecked') return previous
      // 恢复项目时首次探测。失败仍然要求隔离，绝不默认为宿主机。
      enabled = true
    }
    if (typeof enabled !== 'boolean') throw Error('沙箱开关无效。')
    let live
    try {
      live = await this.snapshot()
    } catch {
      // 即使暂时无法联系引擎，返回项目时也不能显示为已经切回宿主机。
      const failed = { state: 'unavailable', detail: '未能确认引擎的执行位置，切换未保存。' }
      this.sandboxes.set(key, failed)
      return failed
    }
    if (live && (live.desktop.busy || live.attention)) throw Error(busyError)
    try {
      // 开启先记住要求；关闭要等活动引擎明确确认后才撤销要求。
      if (enabled && previous?.state !== 'unchecked') this.saveSandbox(key, true)
      this.sandboxes.set(key, { state: 'unavailable' })
      if (enabled) {
        this.validate(cwd)
        await promisify(execFile)(python, [...entry, 'sandbox-check'], {
          cwd: __dirname,
          env: launchEnv(),
          windowsHide: true,
          timeout: 30000,
          maxBuffer: 65536,
        }).catch((e) => {
          throw Error(e.stdout?.trim() || '沙箱检测未完成，请检查安装后重试。')
        })
      }
      if (live && same(live.cwd, cwd) && live.desktop.sandbox !== enabled) {
        const { instanceId, sessionId } = live
        const command = { id: randomUUID(), instanceId, sessionId, type: 'sandbox', enabled }
        const reply = await request(this.session, '/command', command, 30000)
        const updated = await this.snapshot()
        if (
          reply.status !== 'applied' ||
          reply.sandbox !== enabled ||
          updated?.instanceId !== instanceId ||
          updated.desktop.sandbox !== enabled
        )
          throw Error('未能确认受管 Shell 的执行位置。')
      }
      if (!enabled) {
        this.saveSandbox(key, false)
        this.sandboxes.delete(key)
        return { state: 'host' }
      }
      const option = { state: 'on' }
      this.sandboxes.set(key, option)
      return option
    } catch (error) {
      const failed = { state: 'unavailable', detail: error.message }
      this.sandboxes.set(key, failed)
      return failed
    }
  }
  progress(cwd, id, inputIds) {
    this.validate(cwd, id)
    const turns = this.finished.get(JSON.stringify([cwd, id]))
    if (!turns || !Array.isArray(inputIds)) return []
    return [...new Set(inputIds)].filter((key) => turns.has(key)).map((key) => turns.get(key))
  }
  async history(cwd, id) {
    this.validate(cwd, id)
    const result = await promisify(execFile)(python, [...entry, 'history', cwd, ...(id ? [id] : [])], {
      cwd: __dirname,
      env: launchEnv(),
      windowsHide: true,
      timeout: 30000,
      maxBuffer: 16 * 1024 * 1024,
    }).catch((e) => {
      throw Error(reason(e.stderr || '', e.code))
    })
    let page
    try {
      page = JSON.parse(result.stdout)
    } catch {
      throw Error('历史记录暂时无法读取。')
    }
    if (page.error) throw Error(page.error)
    return page
  }
  async snapshot() {
    const s = this.session
    if (!s) return null
    if (!s.record && !s.lookup()) throw Error('若存尚未完成启动，请保留窗口并核对项目配置。')
    const value = await request(s, '/snapshot')
    if (this.session !== s) throw Error(mismatch)
    if (!value.desktop || value.protocol !== 1 || value.pid !== s.pid || value.version !== version)
      throw Error(versionError)
    const { progress, phase, turnId } = value.desktop
    if (progress?.inputId && progress.turnId === turnId && progress.endedAt != null) {
      const key = JSON.stringify([value.cwd, value.sessionId])
      if (!this.finished.has(key)) this.finished.set(key, new Map())
      this.finished.get(key).set(progress.inputId, { ...progress, phase })
    }
    value.desktop.controlledLearning = s.controlledLearning
    return value
  }
  async read(endpoint) {
    const s = this.session
    if (!s) throw Error(mismatch)
    const result = await request(s, endpoint, null, 30000)
    if (s !== this.session) throw Error(mismatch)
    return result
  }
  async open(cwd, id, firstId, controlledLearning = true) {
    this.validate(cwd, id)
    const sandbox = this.sandboxEnabled(cwd)
    if (this.session) {
      const live = await this.snapshot()
      if (!live) throw Error(disconnected)
      if (same(live.cwd, cwd) && live.sessionId === id) return live
      if (live.desktop.busy || live.attention) throw Error(busyError)
      await this.release()
    }
    // 每个子进程都有单独的随机私有目录，不枚举其他终端的连接。
    const dir = path.join(this.profile, 'bridge-' + randomUUID())
    const env = { ...launchEnv(), RUOCUN_DECK_MANAGED: '1', RUOCUN_DESKTOP: '1', AGENT_DECK_HOME: dir }
    if (validID(firstId)) env.RUOCUN_DESKTOP_FIRST_ID = firstId
    const args = [...entry, 'session', '--cwd', cwd, ...(id ? ['--continue', id] : [])]
    if (sandbox) args.push('--sandbox')
    // 显式传 off 也会关闭已有的项目历史采集。关掉自动学习时保留原来的启动参数。
    if (controlledLearning) args.push('--memory-learning', 'controlled')
    const child = spawn(python, args, { cwd, env, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] })
    const s = { child, dir, controlledLearning, pid: null, record: null, ended: false, code: null }
    this.session = s
    let line = '',
      stderr = ''
    child.stdout.setEncoding('utf8')
    child.stderr.setEncoding('utf8')
    child.stdout.on('data', (v) => {
      if (s.pid) return
      line = (line + v).slice(0, 120)
      const hit = line.match(/^RuoCunDesktop:(\d+)\r?\n/)
      if (hit) s.pid = Number(hit[1])
    })
    child.stderr.on('data', (v) => {
      if (!s.record) stderr = (stderr + v).slice(-2048)
    })
    s.exit = new Promise((resolve) => {
      child.once('error', (e) => {
        s.code = e.code
        s.ended = true
        resolve()
      })
      child.once('close', (code) => {
        if (!s.ended) s.code = code
        s.ended = true
        resolve()
      })
    })
    const folder = path.join(dir, 'agents')
    // 首次等待超时后，窗口轮询仍可找到同一进程迟到的连接。绝不另开一个竞争实例。
    s.lookup = () => {
      if (s.ended) {
        this.session = null
        // 账户缺失或未授信会在发布连接前结束，只回收空目录。
        try {
          fs.rmdirSync(folder)
        } catch {}
        try {
          fs.rmdirSync(dir)
        } catch {}
        throw Error(reason(stderr, s.code))
      }
      if (s.pid && fs.existsSync(folder)) {
        const name = fs.readdirSync(folder).find((x) => x.startsWith(s.pid + '-') && x.endsWith('.json'))
        if (name) {
          let record
          try {
            record = JSON.parse(fs.readFileSync(path.join(folder, name), 'utf8'))
          } catch {
            return false
          }
          if (
            record.protocol !== 1 ||
            record.version !== version ||
            record.pid !== s.pid ||
            !validID(record.instanceId) ||
            name !== s.pid + '-' + record.instanceId + '.json' ||
            !same(record.cwd, cwd) ||
            !validID(record.sessionId) ||
            (id && record.sessionId !== id) ||
            !Number.isInteger(record.port) ||
            record.port < 1 ||
            record.port > 65535 ||
            !/^[a-f0-9]{64}$/.test(record.token)
          )
            throw Error(mismatch)
          s.record = record
          stderr = ''
          return true
        }
      }
      return false
    }
    const limit = Date.now() + 45000
    while (Date.now() < limit && !s.lookup()) await delay(70)
    return this.snapshot()
  }
  async command(data) {
    const s = this.session,
      record = s?.record
    if (
      !record ||
      !data ||
      data.instanceId !== record.instanceId ||
      data.sessionId !== record.sessionId ||
      !validID(data.id)
    )
      throw Error(mismatch)
    const { id, sessionId, type, text, promptId, decision, mode, turnId } = data
    if (!['message', 'answer', 'permission', 'stop'].includes(type)) throw Error('不支持此操作。')
    if (type === 'message' && (typeof text !== 'string' || !text.trim() || text.length > 16000))
      throw Error('请输入 1 至 16000 个字符。')
    if (type === 'message') {
      const enabled = this.sandboxEnabled(record.cwd)
      const live = await this.snapshot()
      if (live?.desktop.sandbox !== enabled) throw Error(sandboxError)
    }
    if (type === 'answer' && !validID(promptId)) throw Error('问题已失效。')
    return request(
      s,
      '/command',
      { id, sessionId, instanceId: record.instanceId, type, text, promptId, decision, mode, turnId },
      45000,
    )
  }
  async release(stop = false, preserve = false) {
    const s = this.session
    if (!s) return
    if (!s.record && !s.lookup()) throw Error('托管入口尚未就绪，请先核对启动状态。')
    const control = (type, turnId) =>
      request(
        s,
        '/command',
        {
          type,
          turnId,
          id: randomUUID(),
          sessionId: s.record.sessionId,
          instanceId: s.record.instanceId,
        },
        30000,
      )
    if (!s.ended) {
      let snap = await this.snapshot()
      if (preserve) {
        if (!stop || snap.desktop.phase !== 'unknown' || !snap.desktop.canAbandon || snap.attention)
          throw Error(unresolved)
      } else if (snap.desktop.busy || snap.attention) {
        if (!stop) throw Error(busyError)
        if (snap.desktop.phase === 'running') await control('stop', snap.desktop.turnId)
        else if (snap.desktop.phase !== 'stopping') throw Error(unresolved)
        const end = Date.now() + 30000
        while (Date.now() < end) {
          snap = await this.snapshot()
          if (!snap.desktop.busy && !snap.attention) break
          await delay(125)
        }
      }
      if (!preserve && (snap.desktop.busy || snap.desktop.phase === 'unknown' || snap.attention))
        throw Error(unresolved)
      try {
        if (preserve) await control('abandon', snap.desktop.turnId)
        else await control('shutdown')
      } catch (e) {
        if (!s.ended && e.message !== disconnected) throw e
      }
      await Promise.race([s.exit, delay(30000, undefined, { ref: false })])
    }
    let closed
    try {
      closed = JSON.parse(fs.readFileSync(path.join(s.dir, 'closed.json'), 'utf8'))
    } catch {}
    if (
      !s.ended ||
      s.code !== (preserve ? 74 : 0) ||
      closed?.ok !== !preserve ||
      (preserve && closed?.abandoned !== true) ||
      closed.pid !== s.pid ||
      closed.instanceId !== s.record.instanceId ||
      closed.sessionId !== s.record.sessionId
    )
      throw Error(unresolved)
    this.session = null
    if (preserve) return
    // 清理本实例的小型收据。保留目录内任何无法识别的其他文件。
    try {
      fs.unlinkSync(path.join(s.dir, 'closed.json'))
      fs.rmdirSync(path.join(s.dir, 'agents'))
      fs.rmdirSync(s.dir)
    } catch {}
  }
}
module.exports = { Engine }
