// dsh-astrbot-unified
// AstrBot ↔ DSH 统一桥：
//   /inbound  接任务（AstrBot 的 LLM 调 dsh_ask 时走这里）
//   /append   镜像写入（AstrBot 把聊天推过来）
//   /reset    重置标记
//   /archive  归档
// 只监听 127.0.0.1。

import { createServer } from 'node:http'
import { dirname, join, resolve } from 'node:path'
import { homedir } from 'node:os'
import { randomBytes, randomUUID } from 'node:crypto'
import { readFile, writeFile, mkdir, readdir, stat } from 'node:fs/promises'
import { readFileSync } from 'node:fs'
import { fileURLToPath } from 'node:url'
import { Mapping } from './mapping.js'
import { createAstrBotOps } from './astrbot.js'
import { TurnRegistry } from './turns.js'
import { createSessionOps } from './sessions.js'

export const name = 'dsh-astrbot-unified'
export const inject = ['sessions', 'agents', 'workspaceRegistry', 'sessionPersistence', 'agentPresets']

const DEFAULTS = {
  host: '127.0.0.1',
  port: 3188,
  sourceTag: 'QQ · AstrBot',
  asTurn: true,
  // 反向调 AstrBot 时用的临时会话：用完就删，删不掉的按 TTL 兜底
  astrbotUsername: 'dsh-bridge',
  astrbotSessionPrefix: 'dsh-tmp-',
  astrbotCleanup: true,
  astrbotTtlHours: 6,
  astrbotSweepMinutes: 30,
  // 兜底时是否连「没有 dsh-tmp- 前缀、但归属桥接身份」的会话也一起清。
  // 默认关：keep 过的会话不该被悄悄删掉。手动 /astrbot/sweep 时可以临时开。
  astrbotSweepByUsername: false,
}

function dshHome() { return process.env.DSH_HOME || join(homedir(), '.dsh') }
function dataDir() { return join(dshHome(), 'dsh-astrbot-unified') }


const SKILL_NAME = 'dsh-call-astrbot'
const SKILL_PROVIDER = 'dsh-astrbot-unified'
const SKILL_RANK = 50

/**
 * DSH 对技能元数据的硬性要求（dsh-skill 的 validateCandidate / validateDefinition）。
 * 关键：DSH 只在 provider.list() 外面包了 try/catch，validateCandidate 本身没包，
 * 所以一条不合格的候选会让整轮对话直接失败。这里先在本地过一遍，坏数据不出门。
 */
function skillProblems(candidate, { needsRank = false, needsContent = false } = {}) {
  const bad = []
  if (typeof candidate.name !== 'string' || !/^[a-z0-9]+(?:-[a-z0-9]+)*$/.test(candidate.name)) bad.push('name')
  if (typeof candidate.description !== 'string' || candidate.description.length === 0) bad.push('description')
  if (typeof candidate.source !== 'string') bad.push('source')
  if (candidate.provider !== SKILL_PROVIDER) bad.push('provider')
  // rank 只用于候选排序；加载完整定义时 DSH 不要求它
  if (needsRank && (typeof candidate.rank !== 'number' || !Number.isFinite(candidate.rank))) bad.push('rank')
  if (candidate.whenToUse !== undefined && typeof candidate.whenToUse !== 'string') bad.push('whenToUse')
  const invocation = candidate.invocation
  if (
    invocation === null || typeof invocation !== 'object' ||
    typeof invocation.modelInvocable !== 'boolean' ||
    typeof invocation.userInvocable !== 'boolean'
  ) bad.push('invocation')
  if (needsContent && (typeof candidate.content !== 'string' || candidate.content.length === 0)) bad.push('content')
  return bad
}

/** 读 SKILL.md 并缓存成功结果；读失败不缓存，下次刷新技能时会重试。 */
function bundledCallAstrbotSkill(logger) {
  let cached = null
  const load = () => {
    if (cached !== null) return cached
    const path = resolve(dirname(fileURLToPath(import.meta.url)), `../skills/${SKILL_NAME}/SKILL.md`)
    const raw = readFileSync(path, 'utf8')
    // 解析 frontmatter
    const end = raw.indexOf('\n---\n', 4)
    const fm = end > 0 ? raw.slice(4, end) : ''
    const descMatch = fm.match(/^description:\s*"([^"]+)"/m) || fm.match(/^description:\s*(.+)$/m)
    const description = descMatch ? descMatch[1].trim() : 'Call AstrBot from DSH'
    const content = end > 0 ? raw.slice(end + 5) : raw
    return (cached = {
      meta: {
        name: SKILL_NAME,
        description,
        source: 'bundled',
        provider: SKILL_PROVIDER,
        invocation: { modelInvocable: true, userInvocable: true },
      },
      path,
      content,
    })
  }
  const warn = (what, detail) => {
    // 自己拼好字符串，不依赖各版本 logger 的 printf 支持
    const text = typeof detail === 'string' ? detail : (detail?.message ?? String(detail))
    logger?.warn?.(`[unified] 技能「${SKILL_NAME}」不可用（${what}）：${text}`)
  }

  return {
    name: SKILL_PROVIDER,
    // 任何异常都降级成「暂时没有这个技能」，绝不把问题抛给 DSH 的整轮对话
    list() {
      try {
        const { meta, path } = load()
        const candidate = { ...meta, rank: SKILL_RANK, locator: path }
        const bad = skillProblems(candidate, { needsRank: true })
        if (bad.length) {
          warn('元数据不合格', bad.join('、'))
          return []
        }
        return [candidate]
      } catch (err) {
        warn('读取失败', err)
        return []
      }
    },
    get() {
      try {
        const { meta, content } = load()
        const definition = { ...meta, content }
        const bad = skillProblems(definition, { needsContent: true })
        if (bad.length) {
          warn('定义不合格', bad.join('、'))
          return undefined
        }
        return definition
      } catch (err) {
        warn('读取失败', err)
        return undefined
      }
    },
  }
}

export function apply(ctx, rawConfig = {}) {
  const config = { ...DEFAULTS, ...rawConfig }
  const logger = ctx.logger(name)
  const state = { token: '', server: null }

  // 注册「调用 AstrBot」的技能，让 agent 知道怎么反向调 AstrBot
  ctx.inject(['skills'], (skillCtx) => {
    try {
      skillCtx.skills.registerProvider(() => bundledCallAstrbotSkill(logger))
    } catch (err) {
      logger?.warn?.('[unified] 注册 skill 失败：%s', err?.message ?? err)
    }
  })

  const astrbot = createAstrBotOps({
    configPath: join(dataDir(), 'config.json'),
    bindsPath: join(dataDir(), 'keep-binds.json'),
    logger,
  })
  const turns = new TurnRegistry()
  const mapping = new Mapping(join(dataDir(), 'mapping.json'))
  const ops = createSessionOps(ctx, mapping, config, logger)

  ctx.effect(() => () => { state.server?.close?.() })

  ;(async () => {
    await mapping.load()
    state.token = await loadToken()
    startServer()
    // 定期清理死回合
    setInterval(() => turns.sweep(), 5 * 60 * 1000).unref?.()
    // 回收站：每天清一次超过 30 天的条目
    {
      const run = () => ops.sweepTrash({ keepDays: 30 })
        .then((r) => { if (r.removed.length) logger.info?.('[unified] 回收站清理 %d 条', r.removed.length) })
        .catch((err) => logger.warn?.('[unified] 回收站清理失败：%s', err?.message ?? err))
      setInterval(run, 24 * 60 * 60 * 1000).unref?.()
      setTimeout(run, 5 * 60 * 1000).unref?.()
    }

    // 归档堆积清理：开着的话每轮顺手检查一次，超阈值就删最旧的    // 兜底：进程被杀时临时会话没删掉，按 TTL 扫一遍
    if (config.astrbotCleanup) {
      const every = Math.max(5, Number(config.astrbotSweepMinutes) || 30) * 60 * 1000
      const ttl = Math.max(1, Number(config.astrbotTtlHours) || 6) * 3600 * 1000
      const sweep = () => astrbot.sweepTemp({
        prefix: config.astrbotSessionPrefix || 'dsh-tmp-',
        ttlMs: ttl,
        username: config.astrbotUsername,
        byUsername: config.astrbotSweepByUsername === true,
      }).then((r) => {
        if (r.deleted.length) logger.info?.('[unified] 清掉 AstrBot 临时会话 %d 条', r.deleted.length)
      }).catch((err) => {
        // AstrBot 没起来是常态（手机后台会杀），不要刷屏
        if (!/fetch failed|ECONNREFUSED|timed out/i.test(String(err?.message))) {
          logger.warn?.('[unified] 清理 AstrBot 临时会话失败：%s', err?.message ?? err)
        }
      })
      setInterval(sweep, every).unref?.()
      setTimeout(sweep, 20 * 1000).unref?.()
    }
  })().catch((err) => logger.error?.('[unified] 启动失败：%s', err?.message ?? err))

  async function loadToken() {
    const p = join(dataDir(), 'config.json')
    try {
      const j = JSON.parse(await readFile(p, 'utf8'))
      if (j?.token) return j.token
    } catch { /* 不存在就建 */ }
    const token = randomBytes(24).toString('hex')
    await mkdir(dataDir(), { recursive: true })
    // 顺便生成 AstrBot 侧的占位配置，让用户知道要填什么
    await writeFile(p, JSON.stringify({
      token,
      astrbot_url: 'http://127.0.0.1:6185',
      astrbot_key: '',
      _note: 'astrbot_key 需要在 AstrBot WebUI 里创建（设置 → API Key，勾 im、chat；要让它执行命令还要勾 chat:admin）',
    }, null, 2), { mode: 0o600 })
    return token
  }

  function json(res, code, obj) {
    res.writeHead(code, { 'Content-Type': 'application/json; charset=utf-8' })
    res.end(JSON.stringify(obj))
  }

  async function readBody(req, limit = 4 * 1024 * 1024) {
    const chunks = []
    let size = 0
    for await (const c of req) {
      size += c.length
      if (size > limit) throw new Error('body too large')
      chunks.push(c)
    }
    return Buffer.concat(chunks).toString('utf8')
  }

  function authed(req) {
    const h = req.headers.authorization || ''
    return h === `Bearer ${state.token}`
  }

  // ---------- session/event：把 agent 输出接到对应回合 ----------

  ctx.on('session/event', (session, event) => {
    const sessionId = session?.id
    if (!sessionId) return
    const turn = turns.get(sessionId)
    if (!turn || turn.done) return

    const type = event?.type
    const data = event?.data || {}
    turn.lastEventAt = Date.now()
    if (Number.isFinite(Number(data.turn))) turn.turnNo = Number(data.turn)

    if (type === 'turn/start') {
      turn.turnNo = data.turn
      turn.write('status', { text: `第 ${data.turn} 轮开始` })
    } else if (type === 'assistant/message') {
      const msg = data.message
      const blocks = Array.isArray(msg?.content) ? msg.content : []
      for (const b of blocks) {
        if (b?.type === 'text' && b.text) turn.pushText(b.text)
      }
    } else if (type === 'tool/call') {
      turn.pushTool(data?.name || data?.tool)
    } else if (type === 'turn/end') {
      const reason = data?.reason?.kind || 'completed'
      const errMsg = data?.reason?.error?.message
      if (reason === 'error' && errMsg) {
        // 把上游的真实原因带回去，别让 AstrBot 只看到「执行失败」
        turn.write('error', { message: String(errMsg).slice(0, 500) })
      }
      turn.finish(reason)
      turns.drop(sessionId)
    }
  })

  // ---------- HTTP ----------

  function startServer() {
    const server = createServer(async (req, res) => {
      const url = new URL(req.url, `http://${req.headers.host || 'localhost'}`)
      try {
        if (req.method === 'GET' && url.pathname === '/health') {
          return json(res, 200, {
            ok: true, plugin: name, host: config.host, port: config.port,
            capabilities: ['inbound-task', 'mirror-append', 'mirror-reset', 'mirror-archive', 'session-map', 'astrbot-ask', 'astrbot-cleanup', 'reconcile', 'purge', 'trash', 'trash-restore', 'clean-workspaces'],
          })
        }
        if (!authed(req)) return json(res, 401, { ok: false, error: 'unauthorized' })

        if (req.method === 'GET' && url.pathname === '/map') {
          const umo = url.searchParams.get('umo') || ''
          return json(res, 200, { ok: true, data: umo ? { [umo]: mapping.cidsOf(umo) } : mapping.data })
        }

        // 接任务：AstrBot 的 LLM 决定要 DSH 干活时走这里
        if (req.method === 'POST' && url.pathname === '/inbound') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const umo = String(body?.umo || '').trim()
          const text = String(body?.text || '').trim()
          if (!umo) return json(res, 400, { ok: false, error: 'umo required' })
          if (!text) return json(res, 400, { ok: false, error: 'text required' })

          res.writeHead(200, {
            'Content-Type': 'text/event-stream; charset=utf-8',
            'Cache-Control': 'no-cache, no-transform',
            Connection: 'keep-alive',
            'X-Accel-Buffering': 'no',
          })
          res.write(': ok\n\n')

          // 复用镜像已建的会话：同一个群不另起会话，执行和记录走同一条时间线
          let sessionId = mapping.anySessionOf(umo)
          if (!sessionId) {
            // 还没有镜像过，就先建一个（cid 用固定的 exec key）
            const r = await ops.ensureSession(umo, 'exec', { cwd: body.cwd })
            sessionId = r.sessionId
          } else {
            // 确保它在内存里（重启后可能只在磁盘上）
            await ops.ensureSession(umo, mapping.firstCidOf(umo) || 'exec', { cwd: body.cwd })
          }
          const turn = turns.create({ umo, sessionId, res })
          turn.write('status', { text: '已接入 DSH' })

          const agent = ctx.agents.get?.(sessionId)
          if (!agent) {
            turn.fail(`会话 ${sessionId} 没挂载起来`)
            return
          }
          try {
            agent.followup({
              id: randomUUID(),
              role: 'user',
              content: [{ type: 'text', text }],
              source: { kind: 'user', rpcId: randomUUID() },
            })
          } catch (err) {
            turn.fail(`投递失败：${err?.message ?? err}`)
          }
          return
        }

        // 镜像写入
        if (req.method === 'POST' && url.pathname === '/append') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const { umo, cid, role, text } = body
          if (!umo || !cid) return json(res, 400, { ok: false, error: 'umo 和 cid 必填' })
          if (!text) return json(res, 400, { ok: false, error: 'text 必填' })
          const { sessionId, created } = await ops.ensureSession(umo, cid, { cwd: body.cwd })
          if (role === 'assistant') {
            // turnNo 交给 sessions.js 从日志里取：内存里的回合表在这条路径上是空的
            await ops.appendAsTurn(sessionId, { text, provider: 'astrbot', model: config.sourceTag })
          } else {
            await ops.appendUserMessage(sessionId, text)
          }
          return json(res, 200, { ok: true, sessionId, created })
        }

        if (req.method === 'POST' && url.pathname === '/reset') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const { umo, cid } = body
          if (!umo || !cid) return json(res, 400, { ok: false, error: 'umo 和 cid 必填' })
          const known = mapping.get(umo, cid)
          if (!known) return json(res, 200, { ok: true, skipped: 'no-mapping' })
          await ops.appendResetMarker(known.sessionId)
          return json(res, 200, { ok: true, sessionId: known.sessionId })
        }

        // 列出孤儿会话：**本插件建的**、映射表里没有的（用于排查「删不掉」）
        //
        // 判据必须是「归属」而不是「mapping 里没有」：
        // mapping 只记 QQ 会话，拿它当全集会把用户其它工作区的对话全算成孤儿。
        if (req.method === 'GET' && url.pathname === '/orphans') {
          const snaps = await ctx.sessionPersistence?.list?.() ?? []
          const mapped = new Set()
          for (const cids of Object.values(mapping.data)) {
            for (const rec of Object.values(cids)) {
              if (rec?.sessionId) mapped.add(rec.sessionId)
            }
          }
          const orphans = (snaps || [])
            .filter((x) => ops.ownsSession(x))
            .map((x) => ({ id: x?.header?.id, cwd: x?.header?.cwd }))
            .filter((x) => x.id && !mapped.has(x.id))
          return json(res, 200, { ok: true, count: orphans.length, orphans })
        }

        // 清理所有孤儿会话（映射表里没有的 qq 会话）
        if (req.method === 'POST' && url.pathname === '/clean-orphans') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const snaps = await ctx.sessionPersistence?.list?.() ?? []
          const mapped = new Set()
          for (const cids of Object.values(mapping.data)) {
            for (const rec of Object.values(cids)) if (rec?.sessionId) mapped.add(rec.sessionId)
          }
          const targets = (snaps || [])
            .filter((x) => ops.ownsSession(x))
            .map((x) => ({ id: x?.header?.id, cwd: x?.header?.cwd }))
            .filter((x) => x.id && !mapped.has(x.id))
          const force = body?.force === true
          const removed = []
          const skipped = []
          for (const t of targets) {
            const r = await ops.purge(t.id, { force })
            if (r.deleted) removed.push(t.id)
            else skipped.push({ sessionId: t.id, reason: r.reason })
          }
          logger?.info?.('[unified] 清理孤儿：%d 个', removed.length)
          return json(res, 200, { ok: true, deleted: removed, count: removed.length, skipped })
        }

        // 按 umo 清空：归档该群/私聊下的所有会话（含映射表里没有的孤儿）
        if (req.method === 'POST' && url.pathname === '/archive-umo') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const { umo } = body
          if (!umo) return json(res, 400, { ok: false, error: 'umo 必填' })

          // 1) 映射表里记着的
          const known = mapping.cidsOf(umo).map((cid) => mapping.get(umo, cid)?.sessionId).filter(Boolean)
          // 2) 磁盘上属于该 umo 目录的所有会话（含孤儿）
          const cwd = ops.cwdFor(umo)
          let onDisk = []
          try {
            const snaps = await ctx.sessionPersistence?.list?.()
            onDisk = (snaps || [])
              .filter((x) => {
                const c = x?.header?.cwd
                return typeof c === 'string' && c.toLowerCase() === String(cwd).toLowerCase()
              })
              .map((x) => x?.header?.id ?? x?.id)
              .filter(Boolean)
          } catch (err) {
            logger?.warn?.('[unified] 列磁盘会话失败：%s', err?.message ?? err)
          }

          const all = [...new Set([...known, ...onDisk])]
          // 删除不刚需 agent 参与：引擎有删除通道就直接删，没有才退回归档
          const archived = []
          for (const sid of all) {
            const r = await ops.purge(sid)
            if (r.deleted) archived.push(sid)
            else if (await ops.archive(sid)) archived.push(sid)
          }
          // 清掉映射
          // DSH 会话要没了，绑在它们名下的 AstrBot 长期会话一起清
          let dropped = []
          if (config.astrbotCleanup) {
            for (const sid of all) {
              try {
                const r = await astrbot.dropBound(sid)
                dropped.push(...(r.deleted || []))
              } catch (err) {
                logger?.warn?.('[unified] 清理 %s 的绑定会话失败：%s', sid, err?.message ?? err)
              }
            }
          }
          for (const cid of mapping.cidsOf(umo)) mapping.drop(umo, cid)
          await mapping.save()

          // 工作区空了就删掉实体，否则界面上还留一个空分组
          let removedWorkspace = null
          try {
            const norm = String(cwd).toLowerCase()
            for (const ws of await (ctx.workspaceRegistry?.list?.() ?? [])) {
              if (String(ws?.path || '').toLowerCase() !== norm) continue
              if ((ws.sessionIds?.length ?? 0) > 0) continue     // 还有别的会话，留着
              if (typeof ctx.workspaceRegistry.delete === 'function') {
                await ctx.workspaceRegistry.delete(ws.id)
                removedWorkspace = ws.path
                logger?.info?.('[unified] 删除空工作区 %s', ws.path)
              }
            }
          } catch (err) {
            logger?.warn?.('[unified] 删除空工作区失败：%s', err?.message ?? err)
          }

          logger?.info?.('[unified] 按 umo 清空 %s：归档 %d 个', umo, archived.length)
          return json(res, 200, {
            ok: true, umo, archived, count: archived.length,
            droppedAstrbot: dropped, removedWorkspace,
          })
        }

        if (req.method === 'POST' && url.pathname === '/archive') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const { umo, cid, sessionId } = body
          let target = sessionId
          if (!target) {
            if (!umo || !cid) return json(res, 400, { ok: false, error: 'umo+cid 或 sessionId 必填' })
            target = mapping.get(umo, cid)?.sessionId
          }
          if (!target) return json(res, 200, { ok: true, skipped: 'no-mapping' })
          // 手动删也必须过归属检查：只允许删 <baseCwd>/qq/ 下面的会话，
          // 传错 id 时直接拒，别把用户别的项目对话删了。
          const own = await ops.canTouch(target)
          if (!own.ok && body.force !== true) {
            return json(res, 403, {
              ok: false, sessionId: target, reason: own.reason,
              error: own.reason === 'unknown-owner'
                ? '查不到这个会话的 cwd，为安全起见不删。确认要删就在请求里加 "force": true'
                : `这个会话的 cwd 是 ${own.cwd}，不在本插件的 qq/ 目录下，拒绝删除`,
            })
          }
          // mode=archive 只归档不删（排查/对照用）；默认直接删
          const archiveOnly = body.mode === 'archive'
          const pr = archiveOnly
            ? { deleted: false, archived: await ops.archive(target) }
            : await ops.purge(target, { force: body.force === true })
          const ok = pr.deleted ? true : (pr.archived ?? await ops.archive(target))
          if (umo && cid) { mapping.drop(umo, cid); await mapping.save() }
          // DSH 会话没了，它名下的 AstrBot 长期会话也没用了
          let dropped = null
          if (config.astrbotCleanup) {
            try {
              dropped = await astrbot.dropBound(target)
            } catch (err) {
              logger?.warn?.('[unified] 清理绑定会话失败：%s', err?.message ?? err)
            }
          }
          return json(res, 200, {
            ok, sessionId: target, deleted: pr.deleted,
            reason: pr.reason, via: pr.via, alreadyGone: pr.alreadyGone,
            dropped,
          })
        }

        // 批量删除：给一串 sessionId，逐个删并报告每条的结果
        if (req.method === 'POST' && url.pathname === '/purge') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const ids = Array.isArray(body?.sessionIds) ? body.sessionIds : []
          if (!ids.length) return json(res, 400, { ok: false, error: 'sessionIds 必填' })
          const force = body?.force === true
          const results = []
          for (const sid of ids) {
            // purge 内部已做归属检查（fail-closed）+ 失败退回归档
            const r = await ops.purge(String(sid), { force })
            results.push({ sessionId: sid, ...r })
          }
          const okCount = results.filter((x) => x.deleted).length
          return json(res, 200, { ok: true, total: ids.length, deleted: okCount, results })
        }

        // 手动触发归档清理（不传参就用配置里的阈值）        // 清理空工作区：没有会话、且路径在 qq/ 下面的才删（走引擎的 workspaceRegistry.delete）
        if (req.method === 'POST' && url.pathname === '/clean-workspaces') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const dryRun = body.dryRun !== false      // 默认干跑，防手滑
          const removed = []
          const kept = []
          try {
            const reg = ctx.workspaceRegistry
            for (const ws of await (reg?.list?.() ?? [])) {
              const path = String(ws?.path || '')
              const empty = (ws?.sessionIds?.length ?? 0) === 0
              const mine = ops.ownsSession({ header: { cwd: path } })
              if (!empty || !mine) { kept.push({ path, empty, mine }); continue }
              if (dryRun) { removed.push({ path, dryRun: true }); continue }
              if (typeof reg.delete === 'function') {
                await reg.delete(ws.id)
                removed.push({ path, deleted: true })
              }
            }
          } catch (err) {
            return json(res, 502, { ok: false, error: String(err?.message ?? err) })
          }
          return json(res, 200, { ok: true, dryRun, removed, kept, count: removed.length })
        }

        // 回收站：删除前的会话备份，保留 30 天
        if (req.method === 'GET' && url.pathname === '/trash') {
          try {
            const items = await ops.listTrash()
            return json(res, 200, { ok: true, keepDays: 30, count: items.length, items })
          } catch (err) {
            return json(res, 502, { ok: false, error: String(err?.message ?? err) })
          }
        }

        // 从回收站还原一条：{name} 或 {sessionId}
        if (req.method === 'POST' && url.pathname === '/trash/restore') {
          const body = JSON.parse((await readBody(req)) || '{}')
          let name = String(body?.name || '').trim()
          if (!name && body?.sessionId) {
            const items = await ops.listTrash()
            const hit = items.find((x) => x.sessionId === String(body.sessionId))
            if (!hit) return json(res, 404, { ok: false, error: '回收站里没有这个会话' })
            name = hit.name
          }
          if (!name) return json(res, 400, { ok: false, error: 'name 或 sessionId 必填' })
          try {
            const r = await ops.restoreFromTrash(name)
            return json(res, r.ok ? 200 : 409, r)
          } catch (err) {
            return json(res, 502, { ok: false, error: String(err?.message ?? err) })
          }
        }

        // 手动清回收站：{keepDays} 默认 30，0 = 全清
        if (req.method === 'POST' && url.pathname === '/trash/sweep') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const keepDays = Number.isFinite(Number(body.keepDays)) ? Number(body.keepDays) : 30
          try {
            const r = await ops.sweepTrash({ keepDays })
            return json(res, 200, { ok: true, ...r })
          } catch (err) {
            return json(res, 502, { ok: false, error: String(err?.message ?? err) })
          }
        }

        // 补漏：AstrBot 把某个 cid 最近的完整消息发过来，DSH 比对尾巴后补写缺的。
        //
        // 为什么需要：桥掉线（App 被系统杀、AstrBot 重启）期间的聊天不会推过来，
        // DSH 这边就缺一段记录。恢复后按锚点补，比整段重放安全得多。
        if (req.method === 'POST' && url.pathname === '/reconcile') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const umo = String(body?.umo || '').trim()
          const cid = String(body?.cid || '').trim()
          const items = Array.isArray(body?.items) ? body.items : []
          if (!umo || !cid) return json(res, 400, { ok: false, error: 'umo 和 cid 必填' })
          if (!items.length) return json(res, 200, { ok: true, appended: 0, reason: 'no-items' })

          const known = mapping.get(umo, cid)
          if (!known?.sessionId) {
            // 还没建过会话：整段写进去，相当于补一份完整历史
            const { sessionId } = await ops.ensureSession(umo, cid, { cwd: body.cwd })
            const n = await ops.appendBatch(sessionId, items, { provider: 'astrbot', model: config.sourceTag })
            return json(res, 200, { ok: true, sessionId, appended: n, reason: 'new-session' })
          }

          let sessionId = known.sessionId
          const tail = await ops.tailMessages(umo, cid, Number(body.tailLimit) || 50)
          // 锚点：DSH 尾巴里最后一条，在 AstrBot 历史里从后往前找它的位置
          let start = 0
          if (tail.length) {
            const last = tail[tail.length - 1]
            let idx = -1
            for (let i = items.length - 1; i >= 0; i -= 1) {
              const it = items[i]
              if (String(it?.role) === last.role && String(it?.text ?? '').trim() === last.text) {
                idx = i
                break
              }
            }
            if (idx < 0) {
              // 对不上锚点就不动，免得把整段历史重写一遍
              return json(res, 200, {
                ok: true, sessionId, appended: 0,
                reason: 'no-anchor', tail: last,
              })
            }
            start = idx + 1
          }
          const missing = items.slice(start)
          if (!missing.length) {
            return json(res, 200, { ok: true, sessionId, appended: 0, reason: 'in-sync' })
          }
          // 会话可能只在磁盘上，先挂回内存。
          // 必须用 ensureSession 返回的 id：resume 失败时它会重建一条新会话并改写映射，
          // 还用旧的 id 写就会「会话不可写」（实测踩到）。
          const ensured = await ops.ensureSession(umo, cid, { cwd: body.cwd })
          sessionId = ensured.sessionId
          const n = await ops.appendBatch(sessionId, missing, { provider: 'astrbot', model: config.sourceTag })
          if (n) logger.info?.('[unified] 补写 %s 漏掉的 %d 条消息', umo, n)
          return json(res, 200, { ok: true, sessionId, appended: n, reason: 'backfilled' })
        }

        // ---------- 反向调 AstrBot ----------
        //
        // 为什么不直接让 agent curl /api/v1/chat：那样每问一句都会在 AstrBot 里
        // 留一条 conversation，越积越多还删不掉。这里把「问」和「删」绑在一起。

        // 问 AstrBot 的 LLM，问完就把那条 conversation 删掉
        if (req.method === 'POST' && url.pathname === '/astrbot/ask') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const text = String(body?.text || '').trim()
          if (!text) return json(res, 400, { ok: false, error: 'text 必填' })
          const wantUser = String(body.username || config.astrbotUsername)
          const keep = body.keep === true || body.keepConversation === true
          // 长期会话要绑到某条 DSH 会话上，DSH 那边删了才跟着删。
          // 必须显式传：宿主的 DSH_SESSION_ID 不是调用方会话，默认成它会绑错人。
          const dshSessionId = String(body.dshSessionId || '')
          // 想保留上下文就自己传 sessionId + keep；默认每次一条新的临时会话
          const sessionId = String(body.sessionId || (config.astrbotSessionPrefix || 'dsh-tmp-') + randomUUID())
          let answer = ''
          let username = wantUser
          let error = null
          try {
            const r = await astrbot.chat({ text, sessionId, username: wantUser })
            answer = r.text
            username = r.username      // 可能被换过名，删会话要用生效的那个
          } catch (err) {
            error = String(err?.message ?? err)
          }
          let cleaned = { deleted: false, reason: 'keep' }
          if (keep && dshSessionId && !error) {
            // 记下来：这条 AstrBot 会话属于这条 DSH 会话
            try {
              await astrbot.bind({ dshSessionId, sessionId, username })
              cleaned = { deleted: false, reason: 'bound', dshSessionId }
            } catch (err) {
              logger?.warn?.('[unified] 记录会话绑定失败：%s', err?.message ?? err)
            }
          } else if (!keep && config.astrbotCleanup) {
            try {
              cleaned = await astrbot.dropSession({ sessionId, username })
            } catch (err) {
              // 删不掉不算失败：后台 TTL 扫描会兜底
              cleaned = { deleted: false, reason: String(err?.message ?? err) }
              logger?.warn?.('[unified] 删 AstrBot 会话 %s 失败：%s', sessionId, err?.message ?? err)
            }
          }
          if (error) return json(res, 502, { ok: false, error, sessionId, username, cleaned })
          return json(res, 200, { ok: true, text: answer, sessionId, username, cleaned })
        }

        // 看看 AstrBot 那边现在有哪些会话（排查用）
        if (req.method === 'GET' && url.pathname === '/astrbot/conversations') {
          try {
            const list = await astrbot.listConversations({ pageSize: 100 })
            return json(res, 200, {
              ok: true,
              count: list.length,
              conversations: list.map((c) => ({
                cid: c.cid,
                user_id: c.user_id,
                title: c.title,
                updated_at: c.updated_at,
                temp: String(c.user_id || '').includes(`!${config.astrbotSessionPrefix || 'dsh-tmp-'}`),
              })),
            })
          } catch (err) {
            return json(res, 502, { ok: false, error: String(err?.message ?? err) })
          }
        }

        // 手动扫一次临时会话（TTL 兜底逻辑，只是现在就跑）
        if (req.method === 'POST' && url.pathname === '/astrbot/sweep') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const ttlMs = Number(body.ttlMs ?? (Number(config.astrbotTtlHours) || 6) * 3600 * 1000)
          try {
            const r = await astrbot.sweepTemp({
              prefix: config.astrbotSessionPrefix || 'dsh-tmp-',
              ttlMs: Math.max(0, ttlMs),
              username: config.astrbotUsername,
              byUsername: body.byUsername === true || config.astrbotSweepByUsername === true,
            })
            return json(res, 200, { ok: true, ...r })
          } catch (err) {
            return json(res, 502, { ok: false, error: String(err?.message ?? err) })
          }
        }

        // 看长期会话都绑在哪
        if (req.method === 'GET' && url.pathname === '/astrbot/binds') {
          try {
            return json(res, 200, { ok: true, binds: await astrbot.listBinds() })
          } catch (err) {
            return json(res, 502, { ok: false, error: String(err?.message ?? err) })
          }
        }

        // 某条 DSH 会话没用了 → 删掉它名下所有 AstrBot conversation
        if (req.method === 'POST' && url.pathname === '/astrbot/drop-bound') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const dshSessionId = String(body?.dshSessionId || '').trim()
          if (!dshSessionId) return json(res, 400, { ok: false, error: 'dshSessionId 必填' })
          try {
            return json(res, 200, { ok: true, ...(await astrbot.dropBound(dshSessionId)) })
          } catch (err) {
            return json(res, 502, { ok: false, error: String(err?.message ?? err) })
          }
        }

        // 指定 session_id 删一条
        if (req.method === 'POST' && url.pathname === '/astrbot/drop') {
          const body = JSON.parse((await readBody(req)) || '{}')
          const sessionId = String(body?.sessionId || '').trim()
          if (!sessionId) return json(res, 400, { ok: false, error: 'sessionId 必填' })
          try {
            const r = await astrbot.dropSession({
              sessionId,
              username: String(body.username || config.astrbotUsername),
            })
            return json(res, 200, { ok: true, ...r })
          } catch (err) {
            return json(res, 502, { ok: false, error: String(err?.message ?? err) })
          }
        }

        return json(res, 404, { ok: false, error: 'not found' })
      } catch (err) {
        logger.warn?.('[unified] 请求失败：%s', err?.message ?? err)
        if (!res.headersSent) json(res, 500, { ok: false, error: String(err?.message ?? err) })
      }
    })
    server.listen(config.port, config.host, () => {
      logger.info?.('[unified] listening on http://%s:%s', config.host, config.port)
    })
    state.server = server
  }
}

export default { name, inject, apply }
