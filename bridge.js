/* Answers ComfyUI's page where Comfy Desktop would, so its own Download buttons save on the
   computer that runs ComfyUI.
   Loaded before the page's main script. Also shows a small progress panel. */
(() => {
  'use strict'
  if (window.__comfyDesktop2 || window.electronAPI) return // inside a real Comfy Desktop

  const base = './server_downloads/'
  const realFetch = window.fetch.bind(window)
  const listeners = new Set()
  const known = new Map() // id -> last job shown
  const HELD = ['pending', 'downloading', 'verifying', 'paused']
  let boot = null
  let timer = null
  let polling = false
  let starting = 0

  const post = async (path, data) => {
    const r = await realFetch(base + path, {
      method: 'POST',
      headers: { 'Content-Type': 'application/json' },
      body: JSON.stringify(data)
    })
    if (!r.ok) throw new Error(`HTTP ${r.status}`)
    return r.json()
  }

  // ---- telling the page -------------------------------------------------
  const STATUS = { verifying: 'downloading', approval: 'cancelled' }
  function toEvent(j, status) {
    const total = j.total || undefined
    return {
      id: j.id, url: j.url, filename: j.filename, directory: j.directory,
      status: status || STATUS[j.status] || j.status,
      progress: total ? Math.min(1, j.received / total) : 0,
      receivedBytes: j.received, totalBytes: total,
      speedBytesPerSec: j.speed ?? undefined,
      etaSeconds: j.speed > 0 && total ? Math.max(0, total - j.received) / j.speed : undefined,
      error: j.error || undefined
    }
  }
  function tell(event) {
    for (const f of [...listeners]) {
      try { f(event) } catch (e) { console.error('[server-downloads]', e) }
    }
  }
  function apply(j) {
    const old = known.get(j.id)
    if (old && old.seq >= j.seq) return
    known.set(j.id, j)
    if (!old || (!HELD.includes(old.status) && HELD.includes(j.status))) reveal()
    // The page only believes a result for a job it has first seen start.
    if (!old || (!HELD.includes(old.status) && HELD.includes(j.status))) tell(toEvent(j, 'pending'))
    if (j.status !== 'pending') tell(toEvent(j))
  }

  // ---- keeping up with the server ---------------------------------------
  const busy = () => starting > 0 || [...known.values()].some((j) => HELD.includes(j.status) && j.status !== 'paused')
  async function poll() {
    if (polling) return
    polling = true
    clearTimeout(timer)
    try {
      const r = await realFetch(base + 'jobs', { cache: 'no-store' })
      if (!r.ok) throw new Error(`HTTP ${r.status}`)
      const data = await r.json()
      if (boot !== data.boot) {
        if (boot === null) {
          // first look: do not announce downloads that ended before this page opened
          // (kept as history, behind the small button)
          data.jobs.forEach((j, i) => {
            if (HELD.includes(j.status)) return
            const again = data.jobs.slice(i + 1).some((k) => k.filename === j.filename && k.directory === j.directory)
            known.set(j.id, { ...j, hidden: again || j.status === 'approval' || prefs.hidden.includes(j.id) })
          })
          prefs.hidden = prefs.hidden.filter((id) => known.has(id))
          folded = true // a download that is still going opens the panel again, unless you minimized it
        } else {
          // ComfyUI restarted: its counters began again
          const now = new Set(data.jobs.map((j) => j.id))
          for (const j of known.values()) {
            if (HELD.includes(j.status) && !now.has(j.id)) {
              j.status = 'error'
              j.error = 'ComfyUI restarted during this download.'
              tell(toEvent(j))
            }
            j.seq = -1
          }
        }
        boot = data.boot
      }
      for (const j of data.jobs) apply(j)
      offline = false
    } catch {
      offline = true
    }
    polling = false
    draw()
    timer = setTimeout(poll, busy() ? 500 : 5000)
  }

  // ---- approval pages ----------------------------------------------------
  const opened = new Map()
  function openApproval(repo) {
    if (!/^https:\/\/huggingface\.co\/[\w.-]+\/[\w.-]+$/.test(repo || '')) return
    if (Date.now() - (opened.get(repo) || 0) < 5000) return // several files, one page
    opened.set(repo, Date.now())
    window.open(repo, '_blank', 'noopener') // if the browser blocks it, the panel has a button
  }

  async function control(ref, action) {
    try {
      const { ok } = await post('control', { ref, action })
      poll()
      return ok
    } catch { return false }
  }

  window.__comfyDesktop2 = {
    isRemote: () => false,
    async downloadModel(url, filename, directory) {
      starting++
      try {
        const { job, error } = await post('start', { url, filename, directory })
        if (error) { note(filename, error); return false }
        for (const j of known.values()) {
          if (j.id !== job.id && j.filename === job.filename && j.directory === job.directory && !HELD.includes(j.status)) j.hidden = true
        }
        apply(job)
        if (job.status === 'approval') { openApproval(job.repo); return false }
        return true
      } catch (e) {
        note(filename, 'The server did not answer. Is ComfyUI still running?')
        return false
      } finally {
        starting--
        poll()
      }
    },
    onDownloadProgress(f) { listeners.add(f); return () => listeners.delete(f) },
    async listModelDownloads() {
      const r = await realFetch(base + 'jobs', { cache: 'no-store' })
      return (await r.json()).jobs.filter((j) => HELD.includes(j.status)).map((j) => toEvent(j))
    },
    pauseDownload: (ref) => control(ref, 'pause'),
    resumeDownload: (ref) => control(ref, 'resume'),
    cancelDownload: (ref) => control(ref, 'cancel')
  }

  // ---- approval-only models: keep the page's normal Download button ------
  // The page asks Hugging Face without your token, so it would call these models blocked
  // even after you approved them. Ask the server instead.
  window.fetch = async (input, init) => {
    const response = await realFetch(input, init)
    if (typeof input !== 'string' || init?.method !== 'HEAD' || response.ok) return response
    if (!input.startsWith('https://huggingface.co/') || response.headers.get('x-error-code') !== 'GatedRepo') return response
    try {
      const { ok, size } = await post('size', { url: input })
      if (ok) return new Response(null, { status: 200, headers: size ? { 'content-length': String(size) } : {} })
    } catch { /* fall through to the original answer */ }
    return response
  }

  // ---- progress panel ----------------------------------------------------
  const notes = []
  let offline = false
  let panel = null
  function note(name, text) { notes.push({ name, text }); reveal(); draw() }
  // This browser remembers: minimized, closed, and the finished downloads you hid.
  const prefs = { min: false, closed: false, hidden: [] }
  try {
    const saved = JSON.parse(localStorage.getItem('server-downloads') || '{}')
    prefs.min = saved.min === true
    prefs.closed = saved.closed === true
    if (Array.isArray(saved.hidden)) prefs.hidden = saved.hidden
  } catch { /* start with the defaults */ }
  let folded = false // shown small for now, without you having asked for it
  function save() {
    try { localStorage.setItem('server-downloads', JSON.stringify(prefs)) } catch { /* only lasts until a reload */ }
  }
  function reveal() { // something new: bring a closed panel back
    folded = false
    if (prefs.closed) { prefs.closed = false; save() }
  }
  function minimize(yes) { prefs.min = yes; folded = false; save(); draw() }
  function close() { notes.length = 0; asked = false; prefs.closed = true; save(); draw() }
  let asked = false // you opened the panel yourself, so show it even when the list is empty
  function toggle() {
    if (panel && !prefs.min && !folded) { // open now: put it away, but keep unfinished downloads in sight
      if ([...known.values()].some((j) => HELD.includes(j.status))) minimize(true)
      else close()
      return
    }
    asked = true
    prefs.closed = false
    minimize(false)
    poll()
  }
  const size = (n) => (n >= 2 ** 30 ? (n / 2 ** 30).toFixed(2) + ' GB' : (n / 2 ** 20).toFixed(1) + ' MB') // same counting as the page
  function left(seconds) { // round first, so it never says "1 min 60 s"
    const s = Math.ceil(seconds)
    const min = Math.round(s / 60)
    if (s < 60) return `${s} s`
    return s < 3600 ? `${Math.floor(s / 60)} min ${s % 60} s` : `${Math.floor(min / 60)} h ${min % 60} min`
  }
  function el(tag, style, text) {
    const e = document.createElement(tag)
    if (style) e.style.cssText = style
    if (text !== undefined) e.textContent = text
    return e
  }
  // Colors, corners and buttons come from ComfyUI's own theme; the second value is only a fallback.
  const CSS = `
#server-downloads{pointer-events:auto;position:fixed;z-index:99999;box-sizing:border-box;background:var(--background,#171718);color:var(--foreground,#fff);border:1px solid var(--border,#494a50);border-bottom:0;border-radius:8px 8px 0 0;box-shadow:var(--shadow-md,1px 1px 8px 0 rgb(0 0 0/.4));font:12px/1.45 var(--font-inter,'Inter',sans-serif)}
#server-downloads button{border:0;border-radius:4px;height:24px;padding:0 8px;background:var(--secondary,#262729);color:var(--foreground,#fff);font:inherit;font-weight:500;cursor:pointer}
#server-downloads button:hover{background:var(--accent,#313235)}
#server-downloads button:focus-visible{outline:1px solid var(--ring,#8a8a8a)}
#server-downloads button.icon{display:inline-flex;align-items:center;justify-content:center;width:32px;height:32px;padding:0;flex:none;border-radius:8px;background:transparent;color:var(--muted-foreground,#8a8a8a)}
#server-downloads button.line{background:transparent;height:32px;padding:0 4px 0 12px;font-weight:400}
#server-downloads button.icon:hover{background:var(--accent,#313235)}`
  const MUTED = 'var(--muted-foreground,#8a8a8a)'
  const GOOD = 'var(--success,#00cd72)'
  const WARN = 'var(--warning,#fd9903)'
  const LINE = '1px solid var(--border,#494a50)'
  function button(text, run) {
    const b = el('button', '', text)
    b.type = 'button'
    b.onclick = run
    return b
  }
  function describe(j) {
    const done = j.total ? `${size(j.received)} of ${size(j.total)}` : 'Starting…'
    switch (j.status) {
      case 'pending': return 'Starting…'
      case 'downloading': {
        const s = j.speed > 0 ? ` · ${size(j.speed)}/s · ${left((j.total - j.received) / j.speed)} left` : ''
        return done + s
      }
      case 'verifying': return `${done} · checking the file…`
      case 'paused': return `Paused · ${done}`
      case 'completed': return `Saved on the server in ${j.directory}`
      case 'approval': return 'Needs your approval on Hugging Face. Approve it there, then click Download again.'
      default: return j.error || 'Download failed.'
    }
  }
  const kept = new Map() // id -> { status, row, fill, text }
  let drawn = ''
  function jobRow(j) {
    const held = HELD.includes(j.status)
    const pct = j.total ? Math.min(100, (100 * j.received) / j.total) : 0
    let k = kept.get(j.id)
    if (!k || k.status !== j.status) {
      const row = el('div', 'padding:7px 0;border-top:' + LINE)
      row.append(el('div', 'overflow-wrap:anywhere;font-weight:500', j.filename))
      const fill = el('div', `height:100%;background:${j.status === 'paused' ? MUTED : 'var(--primary,#0b8ce9)'}`)
      if (held) {
        const bar = el('div', 'height:4px;background:var(--secondary,#262729);border-radius:2px;margin:5px 0;overflow:hidden')
        bar.append(fill)
        row.append(bar)
      }
      const text = el('div', 'color:' + (held ? MUTED : j.status === 'completed' ? GOOD : WARN))
      const acts = el('div', 'display:flex;gap:6px;margin-top:5px')
      if (j.status === 'pending' || j.status === 'downloading') acts.append(button('Pause', () => control(j.id, 'pause')))
      if (j.status === 'paused') acts.append(button('Resume', () => control(j.id, 'resume')))
      if (held) acts.append(button('Cancel', () => control(j.id, 'cancel')))
      else {
        if (j.status === 'approval') acts.append(button('Open approval page', () => { opened.delete(j.repo); openApproval(j.repo) }))
        acts.append(button('Hide', () => { const now = known.get(j.id); if (now) now.hidden = true; prefs.hidden.push(j.id); save(); draw() }))
      }
      row.append(text, acts)
      k = { status: j.status, row, fill, text }
      kept.set(j.id, k)
    }
    k.fill.style.width = pct + '%'
    k.text.textContent = (held && j.total ? `${Math.floor(pct)}% · ` : '') + describe(j)
    return k.row
  }
  const SHAPES = { minus: 'M5 12h14', x: 'M18 6 6 18M6 6l12 12', up: 'm18 15-6-6-6 6' }
  function icon(shape, label, run) {
    const b = button('', run)
    b.className = 'icon'
    b.title = label
    b.setAttribute('aria-label', label)
    const make = (tag, set) => {
      const e = document.createElementNS('http://www.w3.org/2000/svg', tag)
      for (const [k, v] of Object.entries(set)) e.setAttribute(k, v)
      return e
    }
    const svg = make('svg', { width: 16, height: 16, viewBox: '0 0 24 24', fill: 'none', stroke: 'currentColor', 'stroke-width': 2, 'stroke-linecap': 'round', 'stroke-linejoin': 'round' })
    svg.append(make('path', { d: SHAPES[shape] }))
    b.append(svg)
    return b
  }
  function summary(shown) {
    const going = shown.filter((j) => HELD.includes(j.status) && j.status !== 'paused')
    const count = (status) => shown.filter((j) => j.status === status).length
    const trouble = notes.length + count('approval') + count('error')
    const parts = []
    if (going.length) {
      const total = going.reduce((n, j) => n + (j.total || 0), 0)
      const got = going.reduce((n, j) => n + (j.total ? j.received : 0), 0)
      parts.push(`${going.length} downloading` + (total ? ` · ${Math.floor((100 * got) / total)}%` : ''))
    }
    if (count('paused')) parts.push(`${count('paused')} paused`)
    if (trouble) parts.push(`${trouble} need${trouble === 1 ? 's' : ''} attention`)
    if (!parts.length) parts.push(shown.length ? `${count('completed')} finished` : 'none')
    return { text: (offline ? 'Downloads (not answering): ' : 'Downloads: ') + parts.join(', '), color: trouble || offline ? WARN : '' }
  }
  // Rise from the bottom edge, just right of the canvas readout (N, V, FPS) in the corner, so the
  // readout stays visible. An open sidebar or bottom panel moves it along.
  const READOUT = 96 // room for the readout
  const GAP = 8 // ComfyUI's own margin around the canvas
  const watcher = new ResizeObserver(() => place())
  let area = null
  function place() {
    if (!panel) return
    const now = document.getElementById('graph-canvas-panel')
    if (now !== area) {
      watcher.disconnect()
      area = now
      if (area) watcher.observe(area)
    }
    const box = area?.getBoundingClientRect()
    const usable = box && box.width > 0 && box.height > 120
    panel.style.left = (usable ? box.left : 64) + READOUT + 'px'
    const below = usable ? innerHeight - box.bottom : 0 // more than the margin: a bottom panel is open
    panel.style.bottom = (below > GAP + 2 ? below - 2 : 0) + 'px'
  }
  addEventListener('resize', place)
  let label = null
  function draw() {
    if (!document.body) return
    const all = [...known.values()].filter((j) => !j.hidden && j.status !== 'cancelled')
    const held = all.filter((j) => HELD.includes(j.status))
    const shown = [...held, ...all.filter((j) => !HELD.includes(j.status)).reverse()] // newest finished first
    const empty = !shown.length && !notes.length
    if (!empty) asked = false
    if (!asked && (empty || (prefs.closed && !held.length))) { panel?.remove(); panel = null; drawn = ''; return }
    if (!panel) {
      if (!document.getElementById('server-downloads-style')) {
        const style = el('style', '', CSS)
        style.id = 'server-downloads-style'
        document.head.append(style)
      }
      panel = el('div')
      panel.id = 'server-downloads'
      // While one of ComfyUI's windows is open, the page ignores clicks elsewhere or treats them as
      // "close this window". Keep clicks on this panel to the panel.
      for (const type of ['pointerdown', 'mousedown', 'touchstart', 'focusin']) panel.addEventListener(type, (e) => e.stopPropagation())
      document.body.append(panel)
    }
    const small = prefs.min || folded
    const rows = small ? [] : shown.map(jobRow)
    for (const id of kept.keys()) if (small || !shown.some((j) => j.id === id)) kept.delete(id)
    // Rebuild only when something was added or removed, so a click never lands on a vanished button.
    const key = JSON.stringify([small, offline, shown.map((j) => [j.id, j.status]), notes.length])
    if (key !== drawn || !panel.firstChild) {
      const x = held.length ? [] : [icon('x', 'Close (press J to show it again)', close)]
      if (small) {
        label = button('', () => minimize(false))
        label.className = 'line'
        label.title = 'Show downloads'
        panel.style.cssText = 'display:flex;align-items:center'
        panel.replaceChildren(label, icon('up', 'Show downloads', () => minimize(false)), ...x)
      } else {
        for (const n of notes) {
          const row = el('div', 'padding:7px 0;border-top:' + LINE)
          row.append(el('div', 'overflow-wrap:anywhere;font-weight:500', n.name), el('div', `color:${WARN};margin-bottom:5px`, n.text))
          row.append(button('Hide', () => { notes.splice(notes.indexOf(n), 1); draw() }))
          rows.push(row)
        }
        const head = el('div', 'display:flex;align-items:center;position:sticky;top:0;background:inherit;margin-right:-12px')
        head.append(el('div', 'font-weight:600;flex:1', offline ? 'Downloads to the server (not answering)' : 'Downloads to the server'),
          icon('minus', 'Minimize', () => minimize(true)), ...x)
        if (empty) rows.push(el('div', `padding:7px 0;border-top:${LINE};color:${MUTED}`, 'No downloads to show. The list starts again when ComfyUI restarts.'))
        const at = panel.scrollTop
        panel.style.cssText = 'width:340px;max-height:45vh;overflow:auto;padding:0 12px 8px'
        panel.replaceChildren(head, ...rows)
        panel.scrollTop = at
      }
      drawn = key
    }
    place()
    if (small) {
      const { text, color } = summary(shown)
      if (label.textContent !== text) label.textContent = text
      label.style.color = color
    }
  }

  // ---- "Show or hide downloads": the J key, ComfyUI's menu and its command search --------------
  // J is free in ComfyUI and in the most-installed plugins, and can be changed in ComfyUI's keyboard
  // settings. It does nothing while you type or while one of ComfyUI's windows is open.
  let tries = 0
  const waiting = setInterval(() => {
    if (++tries > 240) clearInterval(waiting)
    if (!window.app?.registerExtension) return
    clearInterval(waiting)
    const id = 'ServerDownloads.Toggle'
    try {
      window.app.registerExtension({
        name: 'ServerDownloads',
        commands: [{ id, label: 'Show or hide model downloads', menubarLabel: 'Model downloads', icon: 'pi pi-download', function: toggle }],
        keybindings: [{ commandId: id, combo: { key: 'j' } }],
        menuCommands: [{ path: ['View'], commands: [id] }]
      })
    } catch (e) { console.error('[server-downloads] no shortcut:', e) }
  }, 500)

  poll()
})()
