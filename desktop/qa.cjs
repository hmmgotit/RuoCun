'use strict'
// 唯一替身是本机 SSE 模型。真实桌面入口、工作区、审批和受管程序均参与检查。
const { _electron } = require('playwright-core')
const fs = require('node:fs')
const path = require('node:path')
const assert = require('node:assert/strict')
const http = require('node:http')
const { once } = require('node:events')
const { setTimeout: delay } = require('node:timers/promises')
const { version } = require('./package.json')

async function run() {
  fs.mkdirSync(path.join(__dirname, '.test'), { recursive: true })
  const longPath = process.argv.includes('--long-path')
  const base = path.join(__dirname, '.test', 'window-')
  const suffix = path.join(
    '.ruocun',
    'sessions',
    'a'.repeat(20),
    's'.repeat(36),
    'runs',
    'r'.repeat(36),
    'runner-state.json',
  )
  // 六位随机后缀和路径分隔符计入长度。清单与状态记录都应跨过 Windows 旧边界。
  const root = fs.mkdtempSync(longPath ? base.padEnd(264 - suffix.length - 7, 'x') : base)
  const workspace = path.join(root, '示例 项目')
  const user = path.join(root, '.ruocun')
  for (const dir of [workspace, user, 'tmp', 'roaming', 'local', 'data'].map((x) =>
    path.isAbsolute(x) ? x : path.join(root, x),
  ))
    fs.mkdirSync(dir)
  const env = Object.fromEntries(
    [
      'SYSTEMROOT',
      'WINDIR',
      'ComSpec',
      'OS',
      'PATHEXT',
      'PATH',
      'PROCESSOR_ARCHITECTURE',
      'NUMBER_OF_PROCESSORS',
      'SystemDrive',
      'ProgramFiles',
      'ProgramFiles(x86)',
      'RUOCUN_PYTHON',
      'RUOCUN_MXC_EXEC',
    ]
      .filter((k) => process.env[k])
      .map((k) => [k, process.env[k]]),
  )
  Object.assign(env, {
    HOME: root,
    USERPROFILE: root,
    TEMP: path.join(root, 'tmp'),
    TMP: path.join(root, 'tmp'),
    ProgramData: path.join(root, 'data'),
    LOCALAPPDATA: path.join(root, 'local'),
    APPDATA: path.join(root, 'roaming'),
    RUOCUN_LANG: 'zh',
    RUOCUN_USE_KEYCHAIN: '0',
  })
  const portableExe = process.env.RUOCUN_QA_DESKTOP_EXE
  if (portableExe) {
    assert.ok(path.isAbsolute(portableExe), 'RUOCUN_QA_DESKTOP_EXE 必须指向解压后的可执行文件绝对路径。')
    env.RUOCUN_PYTHON = path.join(path.dirname(portableExe), 'runtime', 'python.exe')
  } else {
    env.RUOCUN_PYTHON ||= path.join(
      process.env.USERPROFILE,
      'Apps',
      'RuoCun',
      `venv-windows-v${version}`,
      'Scripts',
      'python.exe',
    )
  }
  const target = path.join(workspace, 'welcome.txt'),
    marker = path.join(workspace, 'check.txt')
  fs.writeFileSync(target, '你好\n')
  fs.writeFileSync(
    path.join(workspace, 'verify.cmd'),
    '@echo off\r\necho verified>>check.txt\r\necho verification-ok\r\n',
  )
  const git = (...args) =>
    require('node:child_process').execFileSync('git', args, {
      cwd: workspace,
      env,
      windowsHide: true,
      stdio: 'pipe',
    })
  git('init', '-q', '-b', 'main')
  const old = path.join(workspace, '此前修改.txt'),
    removed = path.join(workspace, 'remove.txt'),
    extra = path.join(workspace, 'another.txt')
  fs.writeFileSync(old, '已暂存')
  fs.writeFileSync(path.join(workspace, '.gitignore'), 'omit.*\n')
  fs.writeFileSync(removed, '待删除\n')
  git('add', '--', '此前修改.txt', 'remove.txt')
  fs.writeFileSync(old, '用户发送前另有保存')
  const staged = git('ls-files', '--stage')
  const steps = [
    ['Read', { path: 'welcome.txt' }],
    ['Edit', { path: 'welcome.txt', old_string: '你好', new_string: '你好，若存' }],
    ['Bash', { command: 'verify.cmd', description: '检查欢迎语' }],
    '欢迎语已更新，检查完成。',
  ]
  let requests = []
  const server = http.createServer(async (req, res) => {
    let body = ''
    req.setEncoding('utf8')
    for await (const block of req) body += block
    const input = JSON.parse(body)
    requests.push(input)
    const n = requests.length
    const next = steps.shift()
    const step = Array.isArray(next) ? next : null
    const delta = step
      ? {
          role: 'assistant',
          tool_calls: [
            {
              index: 0,
              id: 'tool-' + n,
              type: 'function',
              function: { name: step[0], arguments: JSON.stringify(step[1]) },
            },
          ],
        }
      : { role: 'assistant', content: next || '测试未指定下一项操作。' }
    res.writeHead(200, { 'Content-Type': 'text/event-stream', Connection: 'close' })
    if (typeof next === 'function') return next(res)
    res.end(
      'data: ' +
        JSON.stringify({ choices: [{ index: 0, delta, finish_reason: step ? 'tool_calls' : 'stop' }] }) +
        '\n\ndata: [DONE]\n\n',
    )
  })
  server.listen(0, '127.0.0.1')
  await once(server, 'listening')
  fs.writeFileSync(
    path.join(user, 'config.json'),
    JSON.stringify({
      version: 2,
      activeProfile: 'synthetic',
      profiles: {
        synthetic: {
          provider: 'deepseek',
          model: process.argv.some((a) => ['--timeline', '--groups', '--usage'].includes(a))
            ? 'deepseek-flash'
            : 'synthetic-parent',
          key: 'fake-key-for-local-desktop-test',
          baseUrl: 'http://127.0.0.1:' + server.address().port + '/v1',
        },
      },
    }),
  )
  fs.writeFileSync(
    path.join(user, 'settings.json'),
    JSON.stringify({ permissions: { defaultMode: 'default', ask: ['Edit', 'Bash'] } }),
  )
  let app, w
  const button = (name) => w.getByRole('button', { name, exact: true }).last()
  const input = () => w.getByRole('textbox', { name: '发送消息', exact: true })
  const send = async (text) => {
    await input().fill(text)
    await button('发送').click()
  }
  const finished = async (text) => {
    await w.getByText(text, { exact: true }).last().waitFor()
    await button('停止任务').waitFor({ state: 'hidden' })
    await button('发送').waitFor()
  }
  const launch = async (withProject = true, project = workspace, executable = portableExe) => {
    app = await _electron.launch({
      executablePath: executable || require('electron'),
      args: [
        ...(executable ? [] : [path.join(__dirname, 'desktop.cjs')]),
        ...(withProject ? ['--project', project] : []),
        '--disable-lcd-text',
      ],
      // 便携窗口不得继承外部解释器选择。辅助脚本和终端仍使用包内的真实解释器。
      env: executable ? { ...env, RUOCUN_PYTHON: path.join(root, 'ignored.exe') } : env,
      timeout: 20000,
    })
    w = await app.firstWindow()
    w.setDefaultTimeout(20000)
    w.on('pageerror', () => console.log('页面脚本异常'))
    if (!withProject) {
      await button('选择项目目录').waitFor()
      assert.equal(requests.length, 0)
      await w.screenshot({ path: path.join(root, 'first-run.png') })
      return
    }
    await input().waitFor()
    await w.getByText(path.basename(project), { exact: true }).first().waitFor()
  }
  const exit = async (stop = false, close = () => button('关闭窗口').click()) => {
    const exited = app.waitForEvent('close', { timeout: 35000 })
    await close()
    if (stop) await button('停止并退出').click()
    await exited
    app = null
    const dirs = fs.readdirSync(path.join(env.LOCALAPPDATA, 'RuoCunDesktop'))
    assert.ok(!dirs.some((d) => d.startsWith('bridge-')), '未能确认正常退出')
  }
  try {
    if (process.argv.includes('--window')) {
      const windowQA = require('./window-qa.cjs')
      await launch()
      await windowQA(app, env, button, exit, false)
      await launch()
      await send('读取并修改欢迎语')
      await button('允许本次').waitFor()
      await button('审查').click()
      await button('并排视图').waitFor()
      await windowQA(app, env, button, exit, true)
      assert.equal(fs.readFileSync(target, 'utf8'), '你好\n')
      return
    }
    if (process.argv.includes('--review')) {
      await launch(false)
      await exit()
      const hooks = path.join(user, 'hooks.json')
      fs.writeFileSync(
        path.join(workspace, 'gate.cmd'),
        '@echo off\r\nif exist reject.flag exit /b 2\r\nexit /b 0\r\n',
      )
      fs.writeFileSync(
        hooks,
        JSON.stringify({
          SessionStart: [{ command: 'echo hello>startup.txt' }],
          UserPromptSubmit: [{ command: 'gate.cmd' }],
        }),
      )
      fs.writeFileSync(path.join(workspace, 'note.txt'), 'private-fixture-only')
      steps.splice(0, steps.length, ['Read', { path: 'note.txt' }], '已读取笔记。')
      await launch()
      await send('仅查看笔记')
      await finished('已读取笔记。')
      assert.ok(
        requests
          .at(-1)
          .messages.some(
            (m) => m.role === 'tool' && JSON.stringify(m.content).includes('private-fixture-only'),
          ),
      )
      assert.ok(fs.existsSync(path.join(workspace, 'startup.txt')))
      await button('审查').click()
      const audit = () => w.getByRole('complementary', { name: '审查本轮改动' })
      await audit().getByText('startup.txt', { exact: true }).last().waitFor({ timeout: 6000 })
      await button('关闭审查').click()
      fs.writeFileSync(path.join(workspace, 'reject.flag'), '')
      await send('让检查钩子拒绝本条输入')
      await w
        .getByText(/保留上次审查结果/)
        .first()
        .waitFor()
      assert.equal(requests.length, 2)
      await button('审查').click()
      await audit().getByText('startup.txt', { exact: true }).last().waitFor()
      await exit()
      fs.unlinkSync(hooks)
      fs.writeFileSync(
        path.join(user, 'settings.json'),
        JSON.stringify({ permissions: { defaultMode: 'default', deny: ['Read(note.txt)'] } }),
      )
      await launch()
      await w.getByText('仅查看笔记', { exact: true }).first().click()
      async function verifyHidden() {
        await w
          .getByRole('button', { name: /工具记录/ })
          .first()
          .click()
        await w.getByText('Read', { exact: true }).first().click()
        await w
          .getByText(/未展示历史工具输出/)
          .first()
          .waitFor({ timeout: 6000 })
        assert.ok(!(await w.locator('body').innerText()).includes('private-fixture-only'))
      }
      await verifyHidden()
      await button('接续会话').click()
      await button('接续会话').waitFor({ state: 'hidden' })
      await verifyHidden()
      assert.equal(requests.length, 2)
      fs.writeFileSync(path.join(workspace, '.gitignore'), '#'.repeat(270000))
      steps.push('已检查对比范围。')
      await send('检查超限的忽略规则')
      await finished('已检查对比范围。')
      await button('审查').click()
      await audit()
        .getByText(/未能建立安全基线|缺少可信基线/)
        .first()
        .waitFor()
      assert.doesNotMatch(await audit().innerText(), /暂无文件变化/)
      await button('关闭审查').click()
      fs.writeFileSync(path.join(workspace, '.gitignore'), 'omit.*\n')
      fs.writeFileSync(path.join(workspace, 'binary.dat'), Buffer.from([0, 1, 2, 0]))
      steps.push('此轮只读。')
      await send('不修改任何文件')
      await finished('此轮只读。')
      await button('审查').click()
      await audit()
        .getByText(/二进制/)
        .first()
        .waitFor()
      assert.doesNotMatch(await audit().innerText(), /startup\.txt|private-fixture-only/)
      await exit()
      console.log(
        'Review PASS: first launch, startup hook, rejected submission, resume permissions, missing baseline, binary limit',
      )
      return
    }
    if (process.argv.includes('--learning')) {
      const preference = () => w.getByRole('switch', { name: '受控学习' })
      const rule = '今后这个项目的分页服务超时必须设为 30 秒。'
      steps.splice(0, steps.length, '我会按项目约定处理。', '{"refinements":[],"memories":[]}')
      await launch()
      await button('设置').click()
      assert.equal(await preference().getAttribute('aria-checked'), 'true')
      await w.screenshot({ path: path.join(root, 'learning.png'), animations: 'disabled' })
      await button('关闭').click()
      await send(rule)
      await finished('我会按项目约定处理。')
      assert.equal(requests.length, 2)
      assert.match(JSON.stringify(requests[1].messages), /受控自动积累证据|复核当前项目的工程记忆摘录/)
      await button('设置').click()
      await preference().click()
      assert.equal(await preference().getAttribute('aria-checked'), 'false')
      await w.getByText(/当前引擎的受控学习仍为开启状态/).waitFor()
      await button('关闭').click()
      await exit()
      await launch()
      await button('设置').click()
      assert.equal(await preference().getAttribute('aria-checked'), 'false')
      await button('关闭').click()
      await w
        .getByText(/今后这个项目的分页/)
        .first()
        .click()
      await button('接续会话').click()
      await button('接续会话').waitFor({ state: 'hidden' })
      steps.push('已核对新约定。')
      await send(rule.replace('30', '10'))
      await finished('已核对新约定。')
      assert.equal(requests.length, 3)
      await exit()
      console.log(
        'Learning PASS: default on, synthetic analysis, disable, restart and resume without analysis',
      )
      return
    }
    if (process.argv.includes('--sandbox')) {
      const host = () => button('Shell · 宿主机')
      const isolated = () => button('沙箱 · 已启用')
      const unavailable = () => button('沙箱 · 不可用')
      const snapshot = () => w.evaluate(() => window.ruocunWindow.snapshot())
      const runCmd = async (label, enabled) => {
        const token = enabled ? 'in-mxc' : 'outside-mxc'
        steps.push(['Bash', { command: 'echo ' + token, description: '检查执行位置' }], label)
        await send('测试' + label)
        await button('允许本次').waitFor()
        const state = await snapshot()
        assert.equal(state.desktop.sandbox, enabled)
        assert.equal(state.permissionMode, 'default')
        assert.ok(await (enabled ? isolated() : host()).isDisabled())
        assert.ok(
          await w.evaluate(async () => {
            const live = await window.ruocunWindow.snapshot()
            try {
              await window.ruocunWindow.sandbox(live.cwd, !live.desktop.sandbox)
              return false
            } catch {
              return true
            }
          }),
        )
        await button('允许本次').click()
        await finished(label)
        const output = requests
          .at(-1)
          .messages.filter((m) => m.role === 'tool')
          .at(-1)
        assert.ok(JSON.stringify(output?.content ?? '').includes(token), '命令没有返回预期结果')
      }
      steps.length = 0
      await launch()
      await host().click()
      await isolated().waitFor()
      assert.equal(await snapshot(), null)
      await runCmd('沙箱检查完成。', true)
      await w.screenshot({ path: path.join(root, 'sandbox.png') })
      await isolated().click()
      await host().waitFor()
      assert.equal((await snapshot()).desktop.sandbox, false)
      await runCmd('宿主机检查完成。', false)
      const sessions = path.join(user, 'sessions')
      const locations = fs
        .readdirSync(sessions, { recursive: true })
        .filter((file) => path.basename(file) === 'manifest.json')
        .map(
          (file) => JSON.parse(fs.readFileSync(path.join(sessions, file), 'utf8')).payload.execution_location,
        )
      assert.deepEqual(locations.sort(), ['host', 'sandbox'])
      await host().click()
      await isolated().waitFor()
      assert.equal((await snapshot()).desktop.sandbox, true)
      await exit()
      const other = path.join(root, '另一个项目')
      fs.mkdirSync(other)
      await launch(true, other)
      await host().waitFor()
      await exit()
      await launch()
      await isolated().waitFor()
      await exit()
      env.RUOCUN_MXC_EXEC = path.join(root, 'missing-mxc.exe')
      await launch()
      await unavailable().waitFor()
      await input().fill('不应启动的操作')
      assert.ok(await button('发送').isDisabled())
      assert.equal(await snapshot(), null)
      await unavailable().click()
      await w.screenshot({ path: path.join(root, 'unavailable.png') })
      await button('关闭沙箱并使用宿主机').click()
      await host().waitFor()
      await exit()
      fs.writeFileSync(path.join(env.LOCALAPPDATA, 'RuoCunDesktop', 'sandbox.json'), '{')
      await launch()
      await w.getByText(/无法读取沙箱设置/).waitFor()
      assert.ok(await unavailable().isDisabled())
      await input().fill('配置不可读时不允许隐式使用宿主机')
      assert.ok(await button('发送').isDisabled())
      assert.equal(requests.length, 4)
      await exit()
      console.log('Sandbox PASS: MXC, host, busy lock, project persistence, unavailable', path.basename(root))
      return
    }
    if (process.argv.includes('--usage')) {
      const ring = () => w.locator('button.usageRing')
      const details = () => w.locator('.usageDetails')
      const values = () => details().locator('dd').allInnerTexts()
      const capture = async (name, above) => {
        const { x, y, width, height } = await w.locator('.composer').boundingBox()
        await w.screenshot({
          path: path.join(root, name + '.png'),
          clip: { x: x - 20, y: y - above, width: width + 40, height: height + above + 42 },
          animations: 'disabled',
        })
      }
      const first = '给我一句简短的欢迎语'
      const reply = (content, prompt, hit) => (res) => {
        const delta = { role: 'assistant', content }
        const usage = {
          prompt_tokens: prompt,
          prompt_cache_hit_tokens: hit,
          prompt_cache_miss_tokens: prompt - hit,
        }
        const frame = (fields) => 'data: ' + JSON.stringify(fields) + '\n\n'
        res.end(
          frame({ choices: [{ index: 0, delta, finish_reason: 'stop' }] }) +
            frame({ choices: [], usage }) +
            frame({ choices: [], usage: { completion_tokens: 2500 } }) +
            'data: [DONE]\n\n',
        )
      }
      let finishReply
      const hold = new Promise((resolve) => {
        finishReply = resolve
      })
      steps.splice(0, steps.length, reply('欢迎回来。', 100000, 0), async (res) => {
        await hold
        reply('你好，若存。', 300000, 270000)(res)
      })
      await launch()
      assert.equal(await ring().count(), 0)
      await send(first)
      await finished('欢迎回来。')
      await ring().click()
      await details().waitFor()
      assert.match((await values())[0], /10%/)
      assert.equal((await values())[2], '0%')
      await w.keyboard.press('Escape')
      await details().waitFor({ state: 'hidden' })
      await send('帮我换一句带名字的')
      await button('停止任务').waitFor()
      await ring().hover()
      const tooltip = w.getByRole('tooltip')
      await tooltip.waitFor()
      assert.match(await tooltip.innerText(), /10%/)
      finishReply()
      await finished('你好，若存。')
      assert.match(await tooltip.innerText(), /30%.*300,000\s*\/\s*1,000,000/)
      await capture('usage-hover', 30)
      await ring().click()
      await details().waitFor()
      await tooltip.waitFor({ state: 'hidden' })
      // 上下文只取最后一次请求，缓存命中按 270000 / 400000 加权。合成渠道按内置参考价计费。
      const rows = await values()
      assert.equal(rows.length, 3)
      assert.match(rows[0], /30%/)
      assert.match(rows[1], /^[¥￥]\s*0\.3550*$/)
      assert.equal(rows[2], '67.5%')
      const popover = await w.getByRole('dialog', { name: '会话用量' }).boundingBox()
      assert.ok(popover.y + popover.height <= (await w.locator('.composer').boundingBox()).y)
      await capture('usage', 184)
      await input().click()
      await details().waitFor({ state: 'hidden' })
      await button('新建对话').click()
      await ring().waitFor({ state: 'hidden' })
      steps.push('这次没有用量回执。')
      await send('再试一次')
      await finished('这次没有用量回执。')
      await ring().click()
      await details().waitFor()
      assert.deepEqual(await values(), ['暂无数据', '暂无数据', '暂无数据'])
      await w.getByText(first, { exact: true }).first().click()
      await button('接续会话').waitFor()
      assert.equal(await ring().count(), 0)
      assert.equal(await details().count(), 0)
      await exit()
      await launch()
      await w.getByText(first, { exact: true }).first().click()
      await button('接续会话').click()
      await ring().click()
      await details().waitFor()
      assert.deepEqual(await values(), ['暂无数据', rows[1], rows[2]])
      assert.equal(requests.length, 3)
      await ring().click()
      steps.push(reply('好的。', 200000, 120000), '收到。')
      await send('再来一句')
      await finished('好的。')
      await ring().click()
      await details().waitFor()
      const resumed = await values()
      assert.match(resumed[0], /20%/)
      assert.equal(resumed[2], '65%')
      await ring().click()
      await send('谢谢')
      await finished('收到。')
      await ring().click()
      await details().waitFor()
      const partial = await values()
      assert.equal(partial[0], '暂无数据')
      for (const i of [1, 2]) {
        assert.ok(partial[i].includes(resumed[i]))
        assert.match(partial[i], /部分/)
      }
      assert.equal(requests.length, 5)
      await exit()
      console.log(
        'Usage PASS: latest context, weighted cache, session cost, unknowns and resume',
        path.basename(root),
      )
      return
    }
    if (process.argv.includes('--timeline')) {
      const first = '检查欢迎语文件'
      const activity = () => w.getByRole('region', { name: '本轮进展' })
      const thought = () => activity().first().locator('.kind-thinking')
      const toggle = () => thought().getByRole('button').first()
      const frame = (delta, finish_reason = null) =>
        'data: ' + JSON.stringify({ choices: [{ index: 0, delta, finish_reason }] }) + '\n\n'
      const done = 'data: [DONE]\n\n'
      const note = '先对照项目里的欢迎语，再检查验证命令。'
      let reply
      steps.splice(0, steps.length, (res) => {
        res.write(frame({ role: 'assistant', reasoning_content: note }))
        reply = () =>
          res.end(
            frame({ reasoning_content: '测试凭据 token=sample-secret-' }) +
              frame({ reasoning_content: 'value-12345。' }) +
              frame({ content: '可以开始检查。' }, 'stop') +
              done,
          )
      })
      await launch()
      await send(first)
      await thought().getByText(note, { exact: false }).first().waitFor()
      assert.equal(await toggle().getAttribute('aria-expanded'), 'true')
      reply()
      await finished('可以开始检查。')
      assert.equal(await toggle().getAttribute('aria-expanded'), 'false')
      await toggle().click()
      assert.match(await thought().innerText(), /先对照项目里的欢迎语/)
      assert.doesNotMatch(
        JSON.stringify(await w.evaluate(() => window.ruocunWindow.snapshot())),
        /value-12345/,
      )
      await w.screenshot({ path: path.join(root, 'thought.png') })
      await w.reload()
      await toggle().click()
      assert.match(await thought().innerText(), /先对照项目里的欢迎语/)
      await button('新建对话').click()
      steps.push('你好。')
      await send('你好')
      await finished('你好。')
      assert.equal(await activity().getByRole('button').count(), 0)
      await w.getByText(first, { exact: true }).first().click()
      await toggle().click()
      assert.match(await thought().innerText(), /先对照项目里的欢迎语/)
      assert.ok(!(await w.evaluate(() => JSON.stringify(localStorage))).includes(note))
      assert.equal(requests.length, 2)
      await exit()
      await launch()
      await w.getByText(first, { exact: true }).first().click()
      await w.getByText('可以开始检查。', { exact: true }).last().waitFor()
      assert.equal(await thought().count(), 0)
      assert.ok(!(await w.locator('body').innerText()).includes(note))
      await exit()
      console.log(
        'Timeline PASS: streamed thought, fold, redaction, empty response, switch and restart',
        path.basename(root),
      )
      return
    }
    if (process.argv.includes('--groups')) {
      const command = (command) => ['Bash', { command, description: '核对项目检查' }]
      const confirm = async (name, label) => {
        await w.getByText(new RegExp(name)).last().waitFor()
        await button(label).click()
      }
      fs.writeFileSync(path.join(workspace, 'fail.cmd'), '@echo off\r\nexit /b 7\r\n')
      const first = (res) => {
        const delta = {
          role: 'assistant',
          reasoning_content: '先核对项目检查脚本的退出状态，再单独验证欢迎语。',
          tool_calls: [
            {
              index: 0,
              id: 'verify',
              type: 'function',
              function: { name: 'Bash', arguments: JSON.stringify(command('verify.cmd')[1]) },
            },
          ],
        }
        res.end(
          'data: ' +
            JSON.stringify({ choices: [{ index: 0, delta, finish_reason: 'tool_calls' }] }) +
            '\n\ndata: [DONE]\n\n',
        )
      }
      steps.splice(
        0,
        steps.length,
        first,
        command('fail.cmd'),
        command('echo pending'),
        ['SendUserMessage', { status: 'proactive', message: '命令检查已结束，再请子代理核对欢迎语。' }],
        ['Agent', { task: '核对欢迎语，只回复核对完成', agent_type: 'explore' }],
        '核对完成。',
        '已完成本轮检查。',
      )
      await launch()
      await send('检查项目命令并请子代理核对欢迎语')
      await confirm('verify[.]cmd', '允许本次')
      await confirm('fail[.]cmd', '允许本次')
      await confirm('echo pending', '拒绝')
      await finished('已完成本轮检查。')
      assert.doesNotMatch(await w.locator('body').innerText(), /上一次审批已确认/)
      await w.locator('.changeCard').waitFor()
      const commands = w.locator('.group-command')
      const agents = w.locator('.group-agent')
      assert.match(await commands.innerText(), /1 条失败/)
      assert.match(await commands.innerText(), /1 条被拒绝/)
      await w.locator('.kind-thinking button').click()
      await w.locator('.kind-thinking .progressText').waitFor()
      await commands.getByRole('button').first().click()
      for (const status of ['success', 'failed', 'denied'])
        await commands
          .locator('[data-status="' + status + '"]')
          .first()
          .waitFor({ timeout: 3000 })
      await agents.getByRole('button').first().click()
      for (const status of ['running', 'success'])
        await agents
          .locator('[data-status="' + status + '"]')
          .first()
          .waitFor({ timeout: 3000 })
      const log = await w.locator('.activity').innerText()
      assert.match(log, /先核对项目检查脚本[\s\S]*verify\.cmd[\s\S]*命令检查已结束[\s\S]*开始工作/)
      await w.screenshot({ path: path.join(root, 'groups.png'), animations: 'disabled' })
      assert.equal(requests.length, 7)
      await exit()
      console.log(
        'Groups PASS: command success, failure and denial, proactive update, agent start and finish',
        path.basename(root),
      )
      return
    }
    if (process.argv.includes('--feedback')) {
      const note = '我先核对欢迎语，再改动对应的一行，避免覆盖其他内容。'
      const privateText = 'PRIVATE_SYNTHETIC_ANSWER'
      const first = '检查欢迎语并只修改问候部分'
      const progress = () => w.getByRole('region', { name: '本轮进展' })
      const toggle = () => progress().first().getByRole('button').first()
      const action = (index, name, args) => ({
        index,
        id: 'progress-' + index,
        type: 'function',
        function: { name, arguments: JSON.stringify(args) },
      })
      const explain = (res) => {
        const delta = {
          role: 'assistant',
          reasoning_content: privateText,
          publicSummary: true,
          displayThinking: true,
          tool_calls: [
            action(0, 'SendUserMessage', { status: 'proactive', message: note }),
            action(1, 'Read', { path: 'welcome.txt' }),
          ],
        }
        res.end(
          'data: ' +
            JSON.stringify({ choices: [{ index: 0, delta, finish_reason: 'tool_calls' }] }) +
            '\n\ndata: [DONE]\n\n',
        )
      }
      steps.splice(0, steps.length, explain, steps[1], '欢迎语已更新。')
      await launch()
      await send(first)
      await button('允许本次').waitFor()
      assert.ok(JSON.stringify(requests[0].messages).includes('桌面进展说明'))
      assert.ok(requests[0].tools.some((t) => t.function.name === 'SendUserMessage'))
      assert.ok(!JSON.stringify(requests[1]).includes('ruocun_input_id'))
      await progress().getByText(note, { exact: true }).waitFor()
      assert.doesNotMatch(await w.locator('body').innerText(), new RegExp(privateText))
      assert.ok(
        !(await w.evaluate(async () => JSON.stringify(await window.ruocunWindow.snapshot()))).includes(
          privateText,
        ),
      )
      assert.match(await progress().innerText(), /审批/)
      await w.screenshot({ path: path.join(root, 'active.png'), animations: 'disabled' })
      await button('允许本次').click()
      await finished('欢迎语已更新。')
      assert.doesNotMatch(await w.locator('body').innerText(), /上一次审批已确认/)
      assert.equal(requests.length, 3)
      assert.equal(await toggle().getAttribute('aria-expanded'), 'false')
      await w.screenshot({ path: path.join(root, 'finished.png'), animations: 'disabled' })
      await toggle().click()
      await progress().getByText(note, { exact: true }).waitFor()
      await progress().locator('summary').filter({ hasText: '读取文件' }).first().click()
      await progress().locator('pre').filter({ hasText: '你好' }).first().waitFor()
      await w.screenshot({ path: path.join(root, 'replay.png'), animations: 'disabled' })
      steps.push('现在可以继续了。')
      await send('继续')
      await finished('现在可以继续了。')
      assert.equal(await progress().count(), 2)
      assert.equal(await progress().last().getByRole('button').count(), 0)
      await w.reload()
      await w.getByText('现在可以继续了。', { exact: true }).last().waitFor()
      await progress().nth(1).waitFor()
      await toggle().click()
      await progress().getByText(note, { exact: true }).waitFor()
      await button('新建对话').click()
      steps.push('这是新会话。')
      await send('开始另一段会话')
      await finished('这是新会话。')
      assert.equal(await progress().count(), 1)
      await w.getByText(first, { exact: true }).first().click()
      await w.getByText('现在可以继续了。', { exact: true }).last().waitFor()
      await progress().nth(1).waitFor()
      assert.equal(await progress().count(), 2)
      await toggle().click()
      await progress().getByText(note, { exact: true }).waitFor()
      assert.ok(!(await w.evaluate(() => JSON.stringify(localStorage))).includes(note))
      await exit()
      await launch()
      await w.getByText(first, { exact: true }).first().click()
      await w.getByText('现在可以继续了。', { exact: true }).last().waitFor()
      assert.equal(await progress().count(), 0)
      await w
        .getByRole('button', { name: /工具记录/ })
        .first()
        .waitFor()
      assert.equal(requests.length, 5)
      await exit()
      console.log(
        'Feedback PASS: proactive update, real tool and approval, private reasoning hidden, per-turn replay and restart',
      )
      return
    }
    await launch()
    await w.locator('textarea').fill('读取欢迎语，改成你好，若存，再运行项目检查。')
    await w.locator('textarea').press('Enter')
    await button('允许本次').waitFor()
    assert.equal(fs.readFileSync(target, 'utf8'), '你好\n')
    assert.ok(
      requests[1].messages.some((m) => m.role === 'tool' && JSON.stringify(m.content).includes('你好')),
    )
    fs.writeFileSync(extra, '编辑器同期写入\n')
    fs.writeFileSync(path.join(workspace, 'omit.txt'), 'ignore-me')
    fs.unlinkSync(removed)
    await w.screenshot({ path: path.join(root, 'approval.png') })
    await button('允许本次').click()
    await w
      .getByText(/verify\.cmd/)
      .last()
      .waitFor()
    assert.equal(fs.readFileSync(target, 'utf8'), '你好，若存\n')
    assert.ok(!fs.existsSync(marker))
    await button('允许本次').click()
    await finished('欢迎语已更新，检查完成。')
    assert.equal(fs.readFileSync(marker, 'utf8').trim(), 'verified')
    if (longPath) {
      const sessions = path.join(user, 'sessions')
      const states = fs
        .readdirSync(sessions, { recursive: true })
        .filter((file) => path.basename(file) === 'runner-state.json')
        .map((file) => path.join(sessions, file))
      assert.ok(states.some((file) => file.length >= 264))
      await exit()
      console.log('Long path PASS: one approved desktop command, state path length', states[0].length)
      return
    }
    assert.equal(requests.length, 4)
    await button('审查').click()
    const panel = () => w.getByRole('complementary', { name: '审查本轮改动' })
    await panel().getByText('welcome.txt', { exact: true }).last().waitFor()
    await panel().getByText('check.txt', { exact: true }).last().waitFor()
    await panel().getByText('remove.txt', { exact: true }).last().waitFor()
    await panel().getByText('another.txt', { exact: true }).last().waitFor()
    assert.doesNotMatch(await panel().innerText(), /此前修改|omit\.txt/)
    await button('并排视图').click()
    await button('合并视图').click()
    fs.writeFileSync(extra, '结束后再次修改\n')
    await button('刷新变化').click()
    await delay(500)
    assert.doesNotMatch(await panel().innerText(), /结束后再次修改/)
    assert.match(await panel().innerText(), /编辑器同期写入/)
    assert.deepEqual(git('ls-files', '--stage'), staged)
    await w.screenshot({ path: path.join(root, 'review.png') })
    await button('关闭审查').click()
    console.log(
      'F PASS: before-send baseline, add/edit/delete, concurrent save, frozen result, Git index unchanged',
    )
    await exit()
    // 指定刚结束的真实会话，避免终端的 latest 筛选规则选择另一个会话。
    const sessions = path.join(user, 'sessions')
    const ids = fs.readdirSync(sessions).flatMap((scope) => {
      const folder = path.join(sessions, scope)
      if (!fs.statSync(folder).isDirectory()) return []
      return fs.readdirSync(folder).filter((id) => fs.existsSync(path.join(folder, id, 'session.db')))
    })
    assert.equal(ids.length, 1)
    const terminal = require('node:child_process').spawn(
      env.RUOCUN_PYTHON,
      ['-I', '-X', 'utf8', '-m', 'ruocun', '--cwd', workspace, '--continue', ids[0]],
      {
        env: { ...env, RUOCUN_DECK: '0' },
        cwd: workspace,
        windowsHide: true,
        stdio: 'pipe',
      },
    )
    const exited = once(terminal, 'close')
    terminal.stderr.resume()
    try {
      let buf = ''
      const wait = async () => {
        for await (const chunk of terminal.stdout.iterator({ destroyOnReturn: false })) {
          buf += chunk.toString('utf8')
          if (buf.includes(' > ')) return
        }
        throw Error('合成终端未能持有会话')
      }
      await Promise.race([
        wait(),
        delay(12000, undefined, { ref: false }).then(() => {
          throw Error('等待合成终端超时')
        }),
      ])
      await launch()
      await w
        .getByText(/读取欢迎语/)
        .first()
        .click()
      await w
        .getByText(/另一端正在使用/)
        .first()
        .waitFor()
      assert.ok(await button('接续会话').isDisabled())
      assert.equal(requests.length, 4)
    } finally {
      terminal.stdout.resume()
      terminal.stdin.end('/exit\n')
      const [code] = await exited
      assert.equal(code, 0)
    }
    await exit()
    console.log(`C PASS: v${version} terminal owner retained, released normally`)
    await launch()
    await w
      .getByText(/读取欢迎语/)
      .first()
      .click()
    await w.getByText('欢迎语已更新，检查完成。', { exact: true }).last().waitFor()
    assert.equal(requests.length, 4)
    console.log('A PASS: read, two approvals, edit, execution once, close and reopen')
    const countMarks = () => fs.readFileSync(marker, 'utf8').trim().split(/\r?\n/).length
    const command = ['Bash', { command: 'verify.cmd', description: '检查欢迎语' }]
    const allow = button('允许本次')
    await button('新建对话').click()
    steps.push(command, '已拒绝执行。')
    await send('演练审批，先不要执行')
    await allow.waitFor()
    const beforeBrowse = requests.length
    await w
      .getByText(/读取欢迎语/)
      .first()
      .click()
    await w.getByText('欢迎语已更新，检查完成。', { exact: true }).last().waitFor()
    assert.ok(await button('接续会话').isDisabled())
    await input().fill('保留在历史里的草稿')
    await input().press('Enter')
    assert.equal(await input().inputValue(), '保留在历史里的草稿')
    assert.equal(requests.length, beforeBrowse)
    await w.getByRole('button', { name: /待审批.*返回/ }).click()
    assert.equal(await input().inputValue(), '')
    await button('拒绝').click()
    await finished('已拒绝执行。')
    assert.equal(countMarks(), 1)
    steps.push(command)
    await send('停止这次审批')
    await allow.waitFor()
    const obsolete = await allow.elementHandle()
    await button('停止任务').click()
    await button('发送').waitFor()
    await w
      .getByText(/已停止/)
      .first()
      .waitFor()
    assert.equal(countMarks(), 1)
    steps.push(command, ['AskUserQuestion', { question: '欢迎语用哪种语言？' }], '已记录中文。')
    await send('再次询问并确认语言')
    await allow.waitFor()
    assert.equal(await obsolete.evaluate((el) => el.isConnected), false)
    await button('拒绝').click()
    await w.getByRole('textbox', { name: '回答问题' }).fill('中文')
    await button('提交回答').click()
    await finished('已记录中文。')
    assert.ok(
      requests.at(-1).messages.some((m) => m.role === 'tool' && JSON.stringify(m.content).includes('中文')),
    )
    assert.equal(countMarks(), 1)
    console.log('B PASS: deny, stop pending approval, stale control, question')
    const beforeContinue = requests.length
    await w
      .getByText(/读取欢迎语/)
      .first()
      .click()
    await button('接续会话').click()
    await button('接续会话').waitFor({ state: 'hidden' })
    assert.equal(await input().inputValue(), '保留在历史里的草稿')
    assert.equal(requests.length, beforeContinue)
    steps.push('接续成功。')
    await button('发送').click()
    await finished('接续成功。')
    assert.ok(JSON.stringify(requests.at(-1).messages).includes('欢迎语已更新，检查完成。'))
    assert.ok(!JSON.stringify(requests.at(-1).messages).includes('已记录中文。'))
    console.log('C PASS: browse and draft while busy, resume original context')
    const countBeforeStream = requests.length
    let more
    const hold = new Promise((resolve) => {
      more = resolve
    })
    steps.push(async (res) => {
      const frame = (content, finish_reason = null) =>
        'data: ' + JSON.stringify({ choices: [{ index: 0, delta: { content }, finish_reason }] }) + '\n\n'
      res.write(
        frame('流式文字起点\n\n' + Array.from({ length: 125 }, (_, i) => '第 ' + i + ' 行。').join('\n\n')),
      )
      await Promise.race([hold, delay(12000, undefined, { ref: false })])
      res.end(frame('\n\n流式文字终点', 'stop') + 'data: [DONE]\n\n')
    })
    await send('检验长文本滚动与重连')
    await w.getByText('流式文字起点', { exact: true }).first().waitFor()
    await w.reload()
    await w.getByText('流式文字起点', { exact: true }).first().waitFor()
    const size = w.viewportSize() || (await w.evaluate(() => ({ width: innerWidth, height: innerHeight })))
    await w.mouse.move(Math.floor(size.width * 0.58), Math.floor(size.height * 0.5))
    await w.mouse.wheel(0, -1600)
    await button('回到底部').waitFor()
    more()
    await finished('流式文字终点')
    assert.ok(await button('回到底部').isVisible(), '新消息不应打断上翻阅读')
    await button('回到底部').click()
    assert.equal(await w.getByText('流式文字起点', { exact: true }).count(), 1)
    assert.equal(requests.length, countBeforeStream + 1)
    assert.equal(countMarks(), 1)
    steps.push('长文本' + '汉字'.repeat(12300))
    await send('检验长消息截断提示')
    await w
      .getByText(/内容已截断/)
      .first()
      .waitFor()
    await button('发送').waitFor()
    console.log('D PASS: real renderer reconnect during streaming, scroll anchor, no duplicate, truncation')
    const pulse = path.join(workspace, 'heartbeat.txt')
    fs.writeFileSync(
      path.join(workspace, 'tick.py'),
      "import time\nfor i in range(200):\n with open('heartbeat.txt','a') as out: out.write('x')\n time.sleep(.25)\n",
    )
    fs.writeFileSync(
      path.join(workspace, 'tick.cmd'),
      '@echo off\r\nchcp 65001 >nul\r\n"' + env.RUOCUN_PYTHON.replaceAll('%', '%%') + '" -I tick.py\r\n',
    )
    const ticks = () => (fs.existsSync(pulse) ? fs.statSync(pulse).size : 0)
    async function runBackground(text) {
      const initial = ticks()
      steps.push(['Bash', { command: 'tick.cmd', description: '周期写入测试标记', background: true }], text)
      await send('在后台运行写入检查')
      await allow.click()
      await w.getByText(text, { exact: true }).last().waitFor()
      await w
        .getByText(/仍有任务运行/)
        .first()
        .waitFor()
      await delay(750)
      assert.ok(ticks() > initial, '后台命令未持续写入')
      assert.ok(await button('停止任务').isVisible())
    }
    await runBackground('第一次后台任务已启动。')
    await button('关闭窗口').click()
    await button('继续任务').waitFor()
    await w.screenshot({ path: path.join(root, 'close.png') })
    await button('继续任务').click()
    const live = ticks()
    await delay(900)
    assert.ok(ticks() > live, '继续后没有写入')
    await button('停止任务').click()
    await button('发送').waitFor()
    await w
      .getByText(/已停止/)
      .first()
      .waitFor()
    const stopped = ticks()
    await delay(1200)
    assert.equal(ticks(), stopped)
    await button('审查').click()
    await w.getByText('heartbeat.txt', { exact: true }).last().waitFor()
    await button('关闭审查').first().click()
    await runBackground('第二次后台任务已启动。')
    await exit(true)
    const closed = ticks()
    await delay(1200)
    assert.equal(ticks(), closed)
    console.log('E PASS: actual Windows close choices, stop and quit with verified process cleanup')
    const countBeforeFailure = requests.length
    const account = path.join(user, 'config.json')
    const backup = fs.readFileSync(account)
    fs.unlinkSync(account)
    await launch()
    await send('核对未配置账户')
    await w
      .getByText(portableExe ? /账户或配置不可用.*首次配置\.cmd/ : /账户或配置不可用/)
      .first()
      .waitFor()
    assert.equal(await input().inputValue(), '核对未配置账户')
    fs.writeFileSync(account, backup)
    const localConfig = path.join(workspace, '.ruocun', 'settings.json')
    fs.mkdirSync(path.dirname(localConfig), { recursive: true })
    fs.writeFileSync(localConfig, '{}')
    await send('核对未信任配置')
    await w
      .getByText(portableExe ? /尚未信任.*若存终端\.cmd/ : /尚未信任/)
      .first()
      .waitFor()
    assert.ok(!fs.existsSync(path.join(user, 'trusted.json')))
    await exit()
    let incomplete
    if (portableExe) {
      // 只复制桌面及其启动依赖，模拟用户没有解压 runtime 的情形，不改动被测发布包。
      const source = path.dirname(portableExe)
      const copy = path.join(root, 'incomplete')
      fs.mkdirSync(copy)
      for (const item of fs.readdirSync(source, { withFileTypes: true })) {
        if (
          (item.isDirectory() && ['resources', 'locales'].includes(item.name)) ||
          (item.isFile() && /\.(exe|dll|dat|pak|bin|json)$/i.test(item.name))
        )
          fs.cpSync(path.join(source, item.name), path.join(copy, item.name), { recursive: true })
      }
      incomplete = path.join(copy, path.basename(portableExe))
    } else env.RUOCUN_PYTHON = path.join(root, 'missing.exe')
    await launch(true, workspace, incomplete)
    await send('核对错误安装位置')
    await w
      .getByText(`未找到兼容的若存 v${version}`)
      .first()
      .waitFor()
    assert.equal(requests.length, countBeforeFailure)
    await exit()
    console.log('G PASS: missing account, untrusted project, incompatible launcher, no calls')
  } catch (e) {
    if (w && !w.isClosed()) {
      const body = await w
        .locator('body')
        .innerText({ timeout: 3000 })
        .catch(() => '')
      console.log(
        '测试阶段',
        requests.length,
        body
          .replaceAll(root, '<test>')
          .replace(/fake-key-[\w-]+/g, '***')
          .slice(-750),
      )
      const stop = w.getByRole('button', { name: '停止任务', exact: true }).last()
      if (await stop.isVisible()) {
        await stop.click({ timeout: 2000 }).catch(() => {})
        await stop.waitFor({ state: 'hidden', timeout: 5000 }).catch(() => {})
      }
    }
    throw e
  } finally {
    if (app) {
      // 若异常弹窗无法关闭，终止的仅是本次隔离 Electron 测试进程。
      await Promise.race([
        app.close().catch(() => {}),
        delay(7000, undefined, { ref: false }).then(() => {
          if (!app.process().exitCode) app.process().kill()
        }),
      ])
    }
    server.close()
  }
}
run().catch((e) => {
  console.error(e.message.slice(0, 350))
  process.exitCode = 1
})
