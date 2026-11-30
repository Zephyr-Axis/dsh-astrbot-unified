// 会话操作：按 cid 找/建 DSH 会话、归档、注入消息。
import { createHash, randomUUID } from 'node:crypto'
import { cp, mkdir, readFile, readdir, rename, rm, stat, writeFile } from 'node:fs/promises'
import { join, basename, dirname } from 'node:path'
import { homedir } from 'node:os'

function dshHome() { return process.env.DSH_HOME || join(homedir(), '.dsh') }

const SOURCE_KIND = 'astrbot-mirror'

/**
 * 从 umo 推导出工作目录。
 *   pre-config:GroupMessage:751469861        → <base>/qq/groups/751469861
 *   pre-config:FriendMessage:2242272951      → <base>/qq/private/2242272951
 * 同一个群的不同 conversation 共用一个目录：agent 该看到同一批文件。
 */
export function cwdForUmo(umo, base) {
  const parts = String(umo || '').split(':')
  const kind = parts[1] || ''
  const id = (parts[2] || 'unknown').replace(/[^\w.-]/g, '_')
  const sub = kind === 'GroupMessage' ? join('groups', id)
    : kind === 'FriendMessage' ? join('private', id)
    : join('other', id)
  return join(base, 'qq', sub)
}

export function createSessionOps(ctx, mapping, config, logger) {
  const tag = config.sourceTag ?? 'QQ · AstrBot'

  /** 找一个已存在的活会话 */





  /** 恢复/创建会话时的默认模型选项（照官方 getOrCreateAgent 的做法）。 */
  function defaultAgentOptions() {
    const opts = {}
    try {
      const def = ctx.get?.('agentDefaultModel')?.currentSelection?.()
      if (def?.provider) opts.provider = def.provider
      if (def?.model) opts.model = def.model
    } catch { /* ignore */ }
    return opts
  }

  /** 磁盘上是否存在这个会话（避免把「没在内存」误判为「不存在」）。 */
  async function existsOnDisk(sessionId) {
    try {
      const snaps = await ctx.sessionPersistence?.list?.()
      return Array.isArray(snaps) && snaps.some((x) => (x?.header?.id ?? x?.id) === sessionId)
    } catch {
      return false
    }
  }

  /**
   * 强制把会话缓冲区落到磁盘。
   *
   * 为什么必须调：session.append() 只进内存缓冲，磁盘上的 jsonl 要等 flush 才出现。
   * 不 flush 的话界面上「只有目录没有数据」（实测踩到）。
   */
  async function flushSession(sessionId) {
    const s = live(sessionId)
    if (!s) return false
    try {
      await ctx.sessions?.flush?.(s)
      return true
    } catch (err) {
      logger?.warn?.('[mirror] flush %s 失败：%s', sessionId, err?.message ?? err)
      return false
    }
  }

  /** 给会话设个标题，省得界面显示「新对话」。失败不影响主流程。 */
  async function setTitle(sessionId, title) {
    try {
      const titles = ctx.get?.('sessionTitle') ?? ctx.sessionTitle
      if (!titles || typeof titles.rename !== 'function') return false
      const s = live(sessionId)
      if (!s) return false
      titles.rename(s, title)
      return true
    } catch (err) {
      logger?.debug?.('[mirror] 设置标题失败：%s', err?.message ?? err)
      return false
    }
  }

  /** 拿 agentPresets 服务（不同版本可能挂在 ctx 或 ctx.get） */
  function agentPresetsService() {
    try {
      return ctx.get?.('agentPresets') ?? ctx.agentPresets ?? null
    } catch { return null }
  }

  /**
   * 解析一个当前真实存在的 preset id。
   * 不能写死名字：写死一个已不存在的 preset 会让会话头记上无效值，
   * 之后任何 resume（含界面打开）都会失败。
   */
  async function resolveAgentPreset() {
    const presets = agentPresetsService()
    if (!presets) return undefined
    const wanted = typeof presets.defaultId === 'string' && presets.defaultId.trim()
      ? presets.defaultId.trim()
      : 'standard'
    try {
      if (typeof presets.resolve === 'function') {
        const resolved = await presets.resolve(wanted)
        if (resolved?.id) return resolved.id
      }
      return wanted
    } catch (err) {
      logger?.warn?.('[mirror] agent preset "%s" 不可用：%s', wanted, err?.message ?? err)
      return undefined
    }
  }

  /** preset 需要显式 mount 到 agent 的 ctx 上，不然会话缺上下文 */
  function presetSetup(presetId) {
    if (!presetId) return undefined
    return async (agentCtx) => {
      const presets = agentPresetsService()
      if (!presets?.mount) return
      try {
        await presets.mount(agentCtx, presetId)
      } catch (err) {
        logger?.warn?.('[mirror] mount preset "%s" 失败：%s', presetId, err?.message ?? err)
      }
    }
  }

  /** 已存在会话推回 job 时用的 cwd：按 umo 推导，跟新建时同一套规则。 */
  function knownCwd(umo) {
    const base = config.baseCwd || config.cwd || process.cwd()
    return cwdForUmo(umo, base)
  }

  function live(sessionId) {
    try { return ctx.sessions?.get?.(sessionId) ?? null } catch { return null }
  }


  /** 把会话挂到 cwd 对应的工作区；没有就建一个，省得它在 DSH 里待在「未分组」。 */
  async function attachWorkspace(sessionId, cwd) {
    try {
      const reg = ctx.workspaceRegistry
      if (!reg?.list) return
      const entities = await reg.list()
      const norm = String(cwd).toLowerCase()
      const match = (entities || []).find((ws) => ws?.path && String(ws.path).toLowerCase() === norm)
      if (match?.attachSession) {
        await match.attachSession(sessionId)
        return
      }
      if (typeof reg.create === 'function') {
        const created = await reg.create(cwd, basename(cwd) || cwd)
        if (created?.attachSession) await created.attachSession(sessionId)
        logger?.info?.('[mirror] 新建工作区 %s', cwd)
      }
    } catch (err) {
      logger?.warn?.('[mirror] 挂工作区失败（%s）：%s', cwd, err?.message ?? err)
    }
  }

  /**
   * 拿到 cid 对应的 DSH 会话；没有就新建一个。
   * @returns {{sessionId:string, created:boolean}}
   */
  async function ensureSession(umo, cid, opts = {}) {
    const known = mapping.get(umo, cid)
    if (known?.sessionId) {
      const s = live(known.sessionId)
      const archived = new Set(ctx.workspaceRegistry?.archivedSessionIds ?? [])
      // 归档了就取消归档
      if (archived.has(known.sessionId)) {
        try {
          await ctx.workspaceRegistry.unarchiveSession(known.sessionId)
          logger?.info?.('[mirror] 取消归档 %s', known.sessionId)
        } catch (err) {
          logger?.warn?.('[mirror] 取消归档失败：%s', err?.message ?? err)
        }
      }
      if (s) {
        await attachWorkspace(known.sessionId, knownCwd(umo))
        return { sessionId: known.sessionId, created: false }
      }
      // 不在内存里但磁盘上存在 → 必须 resume，不能重建（重建会撞 "already exists"）
      const onDisk = await existsOnDisk(known.sessionId)
      if (onDisk) {
        try {
          const presetId = await resolveAgentPreset()
          await ctx.agents.resume({
            resumeSessionId: known.sessionId,
            agentOptions: defaultAgentOptions(),
            setup: presetSetup(presetId),
          })
          await attachWorkspace(known.sessionId, knownCwd(umo))
          logger?.info?.('[mirror] 恢复会话 %s', known.sessionId)
          return { sessionId: known.sessionId, created: false }
        } catch (err) {
          logger?.warn?.('[mirror] resume %s 失败：%s，将重建', known.sessionId, err?.message ?? err)
        }
      }
      logger?.warn?.('[mirror] 会话 %s 不存在，为 cid %s 重建', known.sessionId, cid.slice(0, 8))
    }

    // 目录：显式 cwd > 按 umo 推导 > 配置里的 baseCwd
    const base = config.baseCwd || config.cwd || process.cwd()
    const cwd = opts.cwd || cwdForUmo(umo, base)
    try {
      await mkdir(cwd, { recursive: true })   // agents.create 要求目录已存在
    } catch (err) {
      logger?.warn?.('[mirror] 建目录 %s 失败：%s', cwd, err?.message ?? err)
    }
    // 官方写法：cwd 放在 meta 里 + 带上 agentPreset（缺了它界面打不开会话）+ setup 里 mount
    //
    // 关键：sessionId 必须自己生成 UUID，不能让 DSH 用内建的 `session-${counter}`。
    // counter 是进程内的，重启后归零，会跟磁盘上已有的 session-1/session-2 撞车
    // （报 "session session-1 already exists"）。官方插件也是 `session-${randomUUID()}`。
    const presetId = await resolveAgentPreset()
    const created = await ctx.agents.create({
      sessionId: `session-${randomUUID()}`,
      meta: { cwd, ...(presetId ? { agentPreset: presetId } : {}) },
      agentOptions: defaultAgentOptions(),
      setup: presetSetup(presetId),
    })
    const agent = created?.agent ?? created
    const sessionId = agent?.session?.id ?? created?.sessionId ?? created?.id
    if (!sessionId) throw new Error('agents.create 没有返回 sessionId')
    mapping.set(umo, cid, sessionId)
    await mapping.save()
    await attachWorkspace(sessionId, cwd)
    // 标题用 umo 的可读形式，例：QQ · 群 303582303
    const parts = String(umo).split(':')
    const kindLabel = parts[1] === 'GroupMessage' ? '群' : parts[1] === 'FriendMessage' ? '私聊' : '会话'
    await setTitle(sessionId, `${config.sourceTag ?? 'QQ'} · ${kindLabel} ${(parts[2] || '').slice(0, 12)}`)
    logger?.info?.('[mirror] 为 cid %s 新建会话 %s（%s）', cid.slice(0, 8), sessionId, cwd)
    return { sessionId, created: true }
  }


  /**
   * 伪造一个完整回合并写入助手消息。
   *
   * 为什么需要：界面按「回合」分组显示会话，只有 user/message 的会话没有回合，
   * 界面上不显示。这里补上 turn/start → step/start → assistant/message → step/end → turn/end。
   *
   * 风险：assistant/message 需要 turn/step/stream 三个字段，编错会让会话校验失败。
   * 所以调用方必须先备份会话文件。
   */

  /**
   * 写一条「真正的用户消息」：user/message + surfaceOp，role=user，source.kind=user。
   * 这样界面会渲染成用户气泡，跟助手回复明确区分（不像之前两个都包成 assistant）。
   */
  async function appendUserMessage(sessionId, text) {
    const s = live(sessionId)
    if (!s || typeof s.append !== 'function') throw new Error('会话不可写')
    // 带 rpcId：客户端靠它把消息认成「用户提交的」，没有就可能不渲染成用户气泡
    s.append('user/message', {
      id: randomUUID(),
      role: 'user',
      source: { kind: 'user', rpcId: randomUUID() },
      content: [{ type: 'text', text }],
    }, { surfaceOp: 'append' })
    await flushSession(sessionId)
    return true
  }

  /** 会话日志里已经用到第几轮。 */
  function lastTurnNo(sessionId) {
    const s = live(sessionId)
    const log = s?.log
    if (!Array.isArray(log)) return 0
    let max = 0
    for (const e of log) {
      if (e?.type !== 'turn/start') continue
      const n = Number(e?.data?.turn)
      if (Number.isSafeInteger(n) && n > max) max = n
    }
    return max
  }

  async function appendAsTurn(sessionId, { text, turnNo, provider, model }) {
    const s = live(sessionId)
    if (!s || typeof s.append !== 'function') throw new Error('会话不可写')

    // 必须接着日志里最后一轮往下编号。
    // 镜像的两次请求（用户消息 / 助手回复）之间没有活着的回合对象，
    // 调用方传进来的 turnNo 永远是 1；照写会让日志变成
    //   turn/start{turn:1} ... turn/end{turn:1} → turn/start{turn:1} ...
    // 引擎重放时判定「turn/start 没有打开预期的那一轮」→ 整个会话被判为 corrupt
    // → resume 失败 → ensureSession 重建新会话，于是同一个群越聊越多会话。
    const fromLog = lastTurnNo(sessionId) + 1
    const turn = Math.max(fromLog, Number.isSafeInteger(turnNo) && turnNo > 0 ? turnNo : 0)
    const step = 1
    // 关键：assistant/message 的校验强制要求 source.kind === 'model' + provider/model。
    // 标成外部来源会被拒（实测），所以这里如实记成「AstrBot 那边的模型产出的」。
    const src = { kind: 'model', provider: provider || 'astrbot', model: model || 'mirror' }

    s.append('turn/start', { turn })
    s.append('step/start', { turn, step })
    s.append('assistant/message', {
      turn,
      step,
      message: {
        id: randomUUID(),
        role: 'assistant',
        source: src,
        content: [{ type: 'text', text }],
      },
      stream: [],
    }, { surfaceOp: 'append' })
    s.append('step/end', { turn, step })
    s.append('turn/end', { turn, reason: { kind: 'completed' } })
    await flushSession(sessionId)
    return true
  }

  /** 把 content 里的文本块拼起来（忽略图片等非文本块）。 */
  function textOf(content) {
    if (!Array.isArray(content)) return ''
    const parts = []
    for (const b of content) {
      if (b?.type === 'text' && typeof b.text === 'string' && b.text) parts.push(b.text)
    }
    return parts.join('\n').trim()
  }

  /** 会话日志里已经写下的消息（只取正文，按时间顺序）。 */
  function messagesOf(sessionId, limit = 50) {
    const s = live(sessionId)
    const log = s?.log
    if (!Array.isArray(log)) return []
    const out = []
    for (const e of log) {
      if (e?.type === 'user/message') {
        const d = e.data || {}
        // 只认真正的用户消息；system-reminder / runtime-context 那些注入不算
        if ((d.source || {}).kind !== 'user') continue
        const t = textOf(d.content)
        if (t) out.push({ role: 'user', text: t })
      } else if (e?.type === 'assistant/message') {
        const t = textOf(e.data?.message?.content)
        if (t) out.push({ role: 'assistant', text: t })
      }
    }
    return limit > 0 ? out.slice(-limit) : out
  }

  /**
   * 读某个 cid 已经记下的消息尾巴，供 AstrBot 侧比对补漏。
   * 会话不在内存时先 resume，避免把「没挂载」误判成「没有记录」。
   */
  async function tailMessages(umo, cid, limit = 50) {
    const known = mapping.get(umo, cid)
    if (!known?.sessionId) return []
    if (!live(known.sessionId)) {
      // 磁盘上没有就直接返回空：不在这里 resume，
      // 让调用方走 ensureSession（它会 resume 或重建并改写映射）
      if (!(await existsOnDisk(known.sessionId))) return []
      try {
        await ctx.agents.resume({
          resumeSessionId: known.sessionId,
          agentOptions: defaultAgentOptions(),
          setup: presetSetup(await resolveAgentPreset()),
        })
      } catch (err) {
        logger?.warn?.('[unified] 补漏时 resume %s 失败：%s', known.sessionId, err?.message ?? err)
        return []
      }
    }
    return messagesOf(known.sessionId, limit)
  }

  /**
   * 批量补写一串消息（桥掉线期间漏掉的那些）。
   * 按顺序写，助手回复各自包成回合，编号接着会话里已有的往下排。
   */
  async function appendBatch(sessionId, items, { provider, model } = {}) {
    const s = live(sessionId)
    if (!s || typeof s.append !== 'function') throw new Error('会话不可写')
    let turn = lastTurnNo(sessionId)
    let written = 0
    for (const it of items || []) {
      const text = String(it?.text ?? '').trim()
      if (!text) continue
      if (it?.role === 'assistant') {
        turn += 1
        const step = 1
        const src = { kind: 'model', provider: provider || 'astrbot', model: model || 'mirror' }
        s.append('turn/start', { turn })
        s.append('step/start', { turn, step })
        s.append('assistant/message', {
          turn,
          step,
          message: {
            id: randomUUID(),
            role: 'assistant',
            source: src,
            content: [{ type: 'text', text }],
          },
          stream: [],
        }, { surfaceOp: 'append' })
        s.append('step/end', { turn, step })
        s.append('turn/end', { turn, reason: { kind: 'completed' } })
      } else {
        s.append('user/message', {
          id: randomUUID(),
          role: 'user',
          source: { kind: 'user', rpcId: randomUUID() },
          content: [{ type: 'text', text }],
        }, { surfaceOp: 'append' })
      }
      written += 1
    }
    if (written) await flushSession(sessionId)
    return written
  }

  /**
   * 往会话里写一条「外部来源」的消息。
   * 用 user/message + 来源提示词：模型看得到，也知道不是自己说的。
   */
  async function appendExternal(sessionId, { role, text, at, meta }) {
    const s = live(sessionId)
    if (!s) throw new Error(`会话 ${sessionId} 不在内存里`)
    if (typeof s.append !== 'function') throw new Error('会话不支持 append')

    const header = `[外部来源：${tag}${meta?.umo ? ` · ${meta.umo}` : ''}` +
      `${meta?.cid ? ` · 会话 ${String(meta.cid).slice(0, 8)}` : ''}` +
      `${at ? ` · ${new Date(at).toISOString()}` : ''}]`
    const body = `${header}\n${role === 'assistant' ? '对方助手' : '对方用户'}：${text}`

    // user/message 的校验比 assistant 宽松得多：
    // 只需 {id, role:'user', source:{kind}, content:[]}
    s.append('user/message', {
      id: randomUUID(),
      role: 'user',
      source: { kind: SOURCE_KIND },
      content: [{ type: 'text', text: body }],
    }, { surfaceOp: 'append' })
    await flushSession(sessionId)
    return true
  }

  /** 标记「此前的上下文作废」（对应 AstrBot 的 /reset） */
  async function appendResetMarker(sessionId) {
    const s = live(sessionId)
    if (!s) return false
    // 必须带 rpcId：否则界面不渲染成用户气泡，看起来像「没反应」（实测）
    s.append('user/message', {
      id: randomUUID(),
      role: 'user',
      source: { kind: 'user', rpcId: randomUUID() },
      content: [{ type: 'text', text: `[${tag}] —— 对方已重置对话，此前上下文作废 ——` }],
    }, { surfaceOp: 'append' })
    return true
  }

  /**
   * 这个会话归不归本插件管？
   *
   * 只有 cwd 落在 `<baseCwd>/qq/` 下面的才是桥建出来的会话。
   * 其它工作区的会话（用户自己的项目对话）一律不许碰——
   * 之前用「mapping 里没有」当判据，把 /root/workspace 下的正常对话误删了。
   */
  function ownsSession(session) {
    const base = config.baseCwd || config.cwd || process.cwd()
    const root = join(base, 'qq')
    const cwd = String(session?.header?.cwd ?? session?.cwd ?? '')
    if (!cwd) return false
    const norm = cwd.replace(/\\/g, '/').replace(/\/+$/, '')
    const rootNorm = root.replace(/\\/g, '/').replace(/\/+$/, '')
    return norm === rootNorm || norm.startsWith(`${rootNorm}/`)
  }

  /**
   * 从桶目录名反推 cwd。
   *
   * 桶名是 cwd 把 `/` 换成 `-` 得到的，例如
   *   --root-workspace-qq-groups-303582303--  →  /root/workspace/qq/groups/303582303
   * 日志损坏 / 只在磁盘上 / 已经不在 list() 里时，这是唯一还能拿到 cwd 的办法。
   * 反推不出来就返回空串，调用方据此拒绝操作（fail-closed）。
   */
  function cwdFromBucket(dir) {
    const name = basename(String(dir || ''))
    if (!name.startsWith('--') || !name.endsWith('--')) return ''
    const inner = name.slice(2, -2)
    if (!inner) return ''
    return '/' + inner.split('-').filter(Boolean).join('/')
  }

  /** 从磁盘/内存里找一个会话的 header（用来判断归属）。 */
  async function headerOf(sessionId) {
    try {
      const live = ctx.sessions?.get?.(sessionId)
      if (live?.header) return live.header
    } catch { /* ignore */ }
    try {
      const snaps = await ctx.sessionPersistence?.list?.()
      const hit = (snaps || []).find((x) => (x?.header?.id ?? x?.id) === sessionId)
      if (hit?.header) return hit.header
    } catch { /* ignore */ }
    // 兜底：按目录找，从桶名反推 cwd
    try {
      const root = join(dshHome(), 'sessions')
      for (const bucket of await readdir(root)) {
        const dir = join(root, bucket, sessionId)
        try {
          const st = await stat(dir)
          if (!st.isDirectory()) continue
        } catch { continue }
        return { id: sessionId, cwd: cwdFromBucket(bucket) }
      }
    } catch { /* ignore */ }
    return null
  }

  /**
   * 判断能不能动这个会话：**拿不准就拒绝**。
   *
   * 之前是 `if (header && !owns) refuse`——header 拿不到时直接放行，
   * 于是删掉了别的项目的对话。现在改成三态：
   *   true  → 确认是本插件的，可以动
   *   false → 确认不是，拒绝
   *   null  → 查不出来，也拒绝（fail-closed）
   */
  async function canTouch(sessionId) {
    const header = await headerOf(sessionId)
    if (!header) return { ok: false, reason: 'unknown-owner', cwd: '' }
    if (!ownsSession({ header })) return { ok: false, reason: 'out-of-scope', cwd: header.cwd }
    return { ok: true, cwd: header.cwd }
  }

  // ---------- 回收站 ----------
  //
  // 删除前把会话目录**搬**进 trash/，而不是复制后删。
  // 好处：删除失败时文件还在 trash 里可以还原；删除成功也不占双份空间。
  // 保留 30 天，超期由 sweepTrash() 清掉。

  const TRASH_KEEP_DAYS = 30

  function trashDir() { return join(dshHome(), 'dsh-astrbot-unified', 'trash') }

  /** 回收站条目名：<sessionId>__<时间戳>，带元数据方便还原。 */
  function trashName(sessionId) { return `${sessionId}__${Date.now()}` }

  /**
   * 把会话目录搬进回收站（不是复制）。
   * 返回 { dest, meta } —— dest 是回收站里的目录；搬不动返回 null。
   */
  async function moveToTrash(sessionId, meta = {}) {
    const root = join(dshHome(), 'sessions')
    try {
      for (const bucket of await readdir(root)) {
        const dir = join(root, bucket, sessionId)
        try {
          const st = await stat(dir)
          if (!st.isDirectory()) continue
        } catch { continue }
        const dest = join(trashDir(), trashName(sessionId))
        await mkdir(trashDir(), { recursive: true })
        await rename(dir, dest)
        await writeFile(join(dest, '.trash.json'), JSON.stringify({
          sessionId,
          bucket,
          deletedAt: Date.now(),
          ...meta,
        }, null, 2))
        logger?.info?.('[unified] %s 已移入回收站', sessionId)
        return dest
      }
    } catch (err) {
      logger?.warn?.('[unified] 移入回收站失败 %s：%s', sessionId, err?.message ?? err)
    }
    return null
  }

  /**
   * 删除前先留一份到回收站。
   * 走引擎删除通道时会直接删文件，所以这里必须先搬走——
   * 搬走了引擎就找不到文件（会报 not-found），那就先复制一份再让引擎删。
   * 两条路：
   *   viaSeam=true  → 复制（引擎自己删原文件）
   *   viaSeam=false → 直接搬（我们自己删）
   */
  async function backupToTrash(sessionId, { viaSeam = false } = {}) {
    if (!viaSeam) return moveToTrash(sessionId)
    const root = join(dshHome(), 'sessions')
    try {
      for (const bucket of await readdir(root)) {
        const dir = join(root, bucket, sessionId)
        try {
          const st = await stat(dir)
          if (!st.isDirectory()) continue
        } catch { continue }
        const dest = join(trashDir(), trashName(sessionId))
        await mkdir(trashDir(), { recursive: true })
        await cp(dir, dest, { recursive: true })
        await writeFile(join(dest, '.trash.json'), JSON.stringify({
          sessionId, bucket, deletedAt: Date.now(), viaSeam: true,
        }, null, 2))
        return dest
      }
    } catch (err) {
      logger?.warn?.('[unified] 备份到回收站失败 %s：%s', sessionId, err?.message ?? err)
    }
    return null
  }

  /** 列出回收站。 */
  async function listTrash() {
    const dir = trashDir()
    let names = []
    try { names = await readdir(dir) } catch { return [] }
    const out = []
    for (const name of names) {
      const full = join(dir, name)
      try {
        const st = await stat(full)
        if (!st.isDirectory()) continue
        let meta = {}
        try { meta = JSON.parse(await readFile(join(full, '.trash.json'), 'utf8')) } catch { /* 老条目没元数据 */ }
        let bytes = 0
        for (const f of await readdir(full)) {
          try { bytes += (await stat(join(full, f))).size } catch { /* ignore */ }
        }
        const deletedAt = meta.deletedAt ?? st.mtimeMs
        const ageDays = (Date.now() - deletedAt) / 86400000
        out.push({
          name,
          sessionId: meta.sessionId ?? name.split('__')[0],
          deletedAt,
          ageDays: Math.round(ageDays * 10) / 10,
          bytes,
          expiresInDays: Math.max(0, Math.round((TRASH_KEEP_DAYS - ageDays) * 10) / 10),
        })
      } catch { /* 跳过坏条目 */ }
    }
    out.sort((a, b) => b.deletedAt - a.deletedAt)
    return out
  }

  /**
   * 从回收站还原一个会话。
   *
   * 还原到原桶目录下，并清掉 tombstone —— 否则引擎的 assertAdmit 会以
   * not-found 拒绝，会话永远打不开。
   */
  async function restoreFromTrash(name) {
    const src = join(trashDir(), basename(String(name)))
    let meta = {}
    try {
      const st = await stat(src)
      if (!st.isDirectory()) return { ok: false, error: '回收站里没有这一条' }
      try { meta = JSON.parse(await readFile(join(src, '.trash.json'), 'utf8')) } catch { /* ignore */ }
    } catch {
      return { ok: false, error: '回收站里没有这一条' }
    }
    const sessionId = meta.sessionId ?? basename(String(name)).split('__')[0]
    const bucket = meta.bucket ?? `--${String(meta.cwd || '').replace(/^\/+/, '').replace(/[\/]+/g, '-')}--`
    if (!bucket || !bucket.startsWith('--')) return { ok: false, error: '不知道还原到哪个目录' }

    const dest = join(dshHome(), 'sessions', bucket, sessionId)
    try {
      await mkdir(join(dshHome(), 'sessions', bucket), { recursive: true })
      // 引擎删完会在原处留一个空壳目录（只有 session.lock），
      // 那不是冲突——里面没日志就可以直接覆盖。
      try {
        const st = await stat(dest)
        if (st.isDirectory()) {
          const left = await readdir(dest)
          const hasLog = left.some((f) => f.startsWith('session.v') || f.endsWith('.jsonl') || f.endsWith('.zstd'))
          if (hasLog) return { ok: false, error: '目标目录里已有会话日志，先确认没冲突' }
          await rm(dest, { recursive: true, force: true })   // 只有 lock，清掉
        }
      } catch { /* 不存在，正常 */ }
      // 还原前先清 tombstone，否则引擎会拒绝加载
      const marker = join(dshHome(), 'sessions', '.dsh-go-lifecycle',
        createHash('sha256').update(sessionId).digest('hex'), 'deleted.json')
      try { await rm(marker, { force: true }) } catch { /* ignore */ }
      await rename(src, dest)
      await rm(join(dest, '.trash.json'), { force: true })
      logger?.info?.('[unified] 从回收站还原 %s → %s', sessionId, dest)
      return { ok: true, sessionId, path: dest, needRestart: true }
    } catch (err) {
      return { ok: false, error: String(err?.message ?? err) }
    }
  }

  /** 清掉超过保留期的回收站条目。 */
  async function sweepTrash({ keepDays = TRASH_KEEP_DAYS } = {}) {
    const items = await listTrash()
    const removed = []
    for (const it of items) {
      // keepDays=0 表示全清（手动清空回收站）
      if (keepDays > 0 && it.ageDays <= keepDays) continue
      try {
        await rm(join(trashDir(), it.name), { recursive: true, force: true })
        removed.push(it.name)
      } catch (err) {
        logger?.warn?.('[unified] 清理回收站 %s 失败：%s', it.name, err?.message ?? err)
      }
    }
    if (removed.length) logger?.info?.('[unified] 回收站清理 %d 条（超过 %d 天）', removed.length, keepDays)
    return { scanned: items.length, removed }
  }

  /**
   * 强删：连引擎都读不了这个会话（日志损坏）时，按文件层面清理。
   *
   * 什么时候用：镜像早期把 turn 编号写成常量 1，日志里出现
   *   turn/start{turn:1} → turn/end{turn:1} → turn/start{turn:1}
   * 引擎重放时判「turn/start 没有打开预期的那一轮」，整个会话被判 corrupt，
   * `dshGoDeletion.delete` 连读都读不进去，直接拒。这种会话在界面上删不掉。
   *
   * 清理顺序：先摘工作区引用（界面立刻消失），再删文件，最后清派生数据。
   * 只删调用方明确点名的那个 sessionId，绝不按目录批量扫。
   */
  async function forcePurge(sessionId, { force = false } = {}) {
    if (!force) {
      const own = await canTouch(sessionId)
      if (!own.ok) {
        return {
          deleted: false, reason: own.reason,
          hint: own.reason === 'unknown-owner'
            ? '查不到这个会话的 cwd，为安全起见不删。确认要删就带 force:true'
            : `会话 cwd 是 ${own.cwd}，不在 <baseCwd>/qq/ 下面，本插件不删`,
        }
      }
    }
    const root = join(dshHome(), 'sessions')
    const dirs = []
    try {
      for (const bucket of await readdir(root)) {
        const dir = join(root, bucket, sessionId)
        if (basename(dir) !== sessionId) continue
        try {
          const st = await stat(dir)
          if (st.isDirectory()) dirs.push(dir)
        } catch { /* 不存在就算了 */ }
      }
    } catch (err) {
      return { deleted: false, reason: `列会话目录失败：${err?.message ?? err}` }
    }

    // 1) 先把界面上的引用摘掉
    try {
      const reg = ctx.workspaceRegistry
      for (const ws of await (reg?.list?.() ?? [])) {
        if (!ws?.sessionIds?.includes?.(sessionId)) continue
        if (typeof ws.detachSession === 'function') await ws.detachSession(sessionId)
      }
      if (typeof reg?.unarchiveSession === 'function') {
        try { await reg.unarchiveSession(sessionId) } catch { /* 没归档过 */ }
      }
    } catch (err) {
      logger?.warn?.('[unified] 强删时摘工作区引用失败：%s', err?.message ?? err)
    }

    // 2) 先挪进回收站（30 天内可还原），挪不动才真删
    let trashed = 0
    for (const dir of dirs) {
      const dest = await moveToTrash(sessionId, { bucket: basename(dirname(dir)), force: true })
      if (dest) { trashed += 1; continue }
      // 跨文件系统等极端情况：复制到回收站再删原目录
      try {
        const fallback = await backupToTrash(sessionId, { viaSeam: true })
        if (fallback) trashed += 1
        else logger?.warn?.('[unified] %s 无法进回收站，直接删除', dir)
        await rm(dir, { recursive: true, force: true })
      } catch (err) {
        logger?.warn?.('[unified] 强删 %s 失败：%s', dir, err?.message ?? err)
      }
    }

    // 3) 清派生数据
    const forget = async (svc) => {
      try {
        if (typeof svc?.dshGoForget === 'function') await svc.dshGoForget(sessionId)
      } catch { /* 服务可能没装，忽略 */ }
    }
    await forget(ctx.get?.('sessionProjectionCache'))
    await forget(ctx.get?.('sessionQuery'))
    try {
      const cachePath = join(dshHome(), 'storages', 'session_projcache', 'sessions', `${sessionId}.json`)
      await rm(cachePath, { force: true })
    } catch { /* ignore */ }

    return { deleted: true, via: 'force', dirs: dirs.length, trashed }
  }

  /**
   * 直接删除会话（不走归档）。
   *
   * 优先用引擎自带的删除通道 `sessionPersistence.dshGoDeletion.delete`：
   * 它会先摘掉 agent、写 tombstone、再删文件，还会顺手清项目缓存 / 搜索索引 / 工作区引用。
   * 自己 rm 目录会留下「索引里还有、文件没了」的坏状态，所以不能那么干。
   *
   * 返回 { deleted, reason?, via?, alreadyGone?, archived? }
   */
  async function purge(sessionId, { force = false } = {}) {
    // 0) 归属检查（fail-closed）：查不出来 / 不是 qq/ 下的一律拒绝
    if (!force) {
      const own = await canTouch(sessionId)
      if (!own.ok) {
        logger?.warn?.('[unified] 拒绝删除 %s：%s（cwd=%s）', sessionId, own.reason, own.cwd || '未知')
        return {
          deleted: false, reason: own.reason,
          hint: own.reason === 'unknown-owner'
            ? '查不到这个会话的 cwd，为安全起见不删。确认要删就带 force:true'
            : `会话 cwd 是 ${own.cwd}，不在 <baseCwd>/qq/ 下面，本插件不删`,
        }
      }
    }
    // 1) 先把 agent 摘掉，否则删除通道会以 writer-held 拒绝
    try {
      const agent = ctx.agents?.get?.(sessionId)
      if (agent) {
        if (typeof agent.dshGoDispose === 'function') {
          agent.dshGoDeleting = true
          await agent.dshGoDispose()
        } else if (typeof ctx.agents?.dispose === 'function') {
          await ctx.agents.dispose(sessionId)
        }
      }
    } catch (err) {
      logger?.warn?.('[unified] 删除前摘除 agent %s 失败：%s', sessionId, err?.message ?? err)
    }

    // 2) 先留一份到回收站。
    //    有引擎删除通道时用「复制」（引擎自己删原文件），没有时用「搬运」。
    const seam = ctx.sessionPersistence?.dshGoDeletion
    const hasSeam = !!(seam && typeof seam.delete === 'function')
    await backupToTrash(sessionId, { viaSeam: hasSeam })

    // 3) 走引擎的删除通道
    if (hasSeam) {
      // cleanup 要交给各服务自己收尾：项目缓存 / 搜索索引 / 工作区引用，
      // 少一个都会留下「索引里有、文件没了」的残留。
      const forget = (svc) => (typeof svc?.dshGoForget === 'function' ? svc.dshGoForget(sessionId) : undefined)
      try {
        await seam.delete(sessionId, {
          validate: async () => {},
          dispose: async () => {},
          cleanup: async () => {
            await forget(ctx.get?.('sessionProjectionCache'))
            await forget(ctx.get?.('sessionQuery'))
            await forget(ctx.workspaceRegistry)
          },
        })
        return { deleted: true, via: 'seam' }
      } catch (err) {
        const code = err?.code ?? ''
        if (code === 'not-found') return { deleted: true, via: 'seam', alreadyGone: true }
        logger?.warn?.('[unified] 删除 %s 失败（%s）：%s', sessionId, code || 'unknown', err?.message ?? err)
        // 常见拒绝原因：
        //   writer-held     —— agent 还挂着（上面摘除失败）
        //   session-active  —— 会话里有 active 的 goal，或还有活着的回合
        //   session-related —— 是 subagent 会话，或挂着定时任务
        // 这些都退一步：先归档把界面上的引用摘掉，文件留给用户手动处理。
        const msg = String(err?.message ?? err)
        // 日志损坏（corrupt）：引擎读不进去，只能按文件强删
        if (/corrupt|SessionFormatError|does not open the expected turn/i.test(msg)) {
          logger?.warn?.('[unified] %s 日志损坏，改走强删', sessionId)
          const r = await forcePurge(sessionId)
          return { ...r, reason: 'corrupt', engineError: msg.slice(0, 200) }
        }
        const archived = await archive(sessionId)
        return {
          deleted: false,
          reason: code || msg,
          archived,
          hint: code === 'session-active' ? '会话里有正在进行的回合或目标，先停掉再删'
            : code === 'writer-held' ? '会话还被 agent 占着，重启 dsh web 后再试'
            : code === 'session-related' ? '这是子代理会话或挂着定时任务，不能单独删'
            : undefined,
        }
      }
    }

    // 3) 没有删除通道（旧引擎）：退回归档
    logger?.warn?.('[unified] 这台引擎没有删除通道，%s 改为归档', sessionId)
    const ok = await archive(sessionId)
    return { deleted: false, reason: 'no-seam', archived: ok }
  }

  /**
   * 归档会话（AstrBot 删了对应 conversation）。
   *
   * 注意：DSH 的 archiveSession 只往 archivedSessionIds 加标记，
   * **不会从 workspace.sessionIds 里摘掉**（注释里明说「归档的会话仍占着槽位」）。
   * 而界面列表读的是 sessionIds，所以必须自己补这一步，否则「归档了但还显示」。
   */
  async function archive(sessionId) {
    try {
      await ctx.workspaceRegistry.archiveSession(sessionId, { stopActivity: true })
    } catch (err) {
      logger?.warn?.('[unified] 归档 %s 失败：%s', sessionId, err?.message ?? err)
      return false
    }
    // 从所有工作区的 sessionIds 里摘掉
    try {
      const reg = ctx.workspaceRegistry
      for (const ws of await (reg?.list?.() ?? [])) {
        if (!ws?.sessionIds?.includes?.(sessionId)) continue
        if (typeof ws.detachSession === 'function') {
          await ws.detachSession(sessionId)
          logger?.info?.('[unified] 已从工作区 %s 摘除 %s', ws.path, sessionId)
        }
      }
    } catch (err) {
      logger?.warn?.('[unified] 摘除 %s 时出错：%s', sessionId, err?.message ?? err)
    }
    return true
  }

  return {
    ensureSession, appendExternal, appendResetMarker, appendAsTurn,
    appendUserMessage, archive, setTitle, flushSession, purge, forcePurge, ownsSession, headerOf, canTouch, cwdFromBucket, backupToTrash,
    moveToTrash, listTrash, restoreFromTrash, sweepTrash,
    tailMessages, appendBatch,
    // 已绑定 base 的版本，调用方不用自己算
    cwdFor: (umo) => cwdForUmo(umo, config.baseCwd || config.cwd || process.cwd()),
  }
}
