// CSS allocates spare height. The handle adds a minimum only; it never pins
// the rest of the form or prevents a larger viewport from filling the panel.
function fitWritingArea(input) {
  const grip = input.ownerDocument.createElement('button')
  grip.type = 'button'
  grip.className = 'write-grip'
  grip.title = '拖动或用上下键调整高度，双击或按 Home 恢复自适应'
  grip.setAttribute('aria-label', grip.title)
  input.classList.add('write-main')
  input.after(grip)
  let drag
  const resize = height => {
    const value = Math.min(3000, Math.round(height))
    if (value <= 96) input.style.removeProperty('--write-min')
    else input.style.setProperty('--write-min', value + 'px')
    grip.textContent = value > 96 ? '恢复自适应' : ''
  }
  grip.onpointerdown = event => {
    if (event.button !== 0) return
    drag = { start: event.clientY, height: input.offsetHeight }
    grip.setPointerCapture(event.pointerId)
  }
  grip.onpointermove = event => {
    if (drag && Math.abs(event.clientY - drag.start) > 3) {
      drag.moved = true
      resize(drag.height + event.clientY - drag.start)
    }
  }
  grip.onlostpointercapture = () => { drag = null }
  grip.onpointerup = () => { if (drag && !drag.moved) resize(0) }
  grip.ondblclick = () => resize(0)
  grip.onkeydown = e => {
    if (['ArrowDown','ArrowUp','Home','Enter',' '].includes(e.key)) {
      e.preventDefault()
      resize(e.key === 'ArrowDown' ? input.offsetHeight + 48 : e.key === 'ArrowUp' ? input.offsetHeight - 48 : 0)
    }
  }
}

function createSongStudio() {
  const el = id => document.getElementById("song" + id)
  const lyrics = el("Lyrics"), style = el("Style"), form = el("Form")
  const seconds = el("Seconds"), seed = el("Seed"), candidate = el("Candidate")
  const player = el("Player"), link = el("Download"), canvas = el("Wave")
  const submit = form.querySelector("[type=submit]")
  const call = (action, args = {}) => sdk.capabilities.call("music.creation", {action, ...args})
  let visible = false, locked = true, busy = false, spec, timer, version = 0, playId = 0, url, selected
  fitWritingArea(lyrics)
  const message = text => { el("Message").textContent = text }
  function check() {
    el("Count").textContent = lyrics.value.length + (spec ? " / " + spec.lyrics : "")
    document.getElementById("styleCount").textContent = style.value.length + (spec ? " / " + spec.style : "")
    el("Duration").textContent = spec ? seconds.value + " 秒" : "—"
    el("Summary").textContent = spec ? "1 首 · 最长 " + seconds.value + " 秒" : "等待读取规格"
    submit.disabled = locked || busy || !spec?.accepting || !lyrics.value.trim() || !style.value.trim() ||
      lyrics.value.length > spec.lyrics || style.value.length > spec.style || !form.checkValidity()
  }
  form.oninput = check
  function stop() {
    playId++
    player.ontimeupdate = null
    player.pause()
    player.removeAttribute("src")
    player.load()
    if (url) URL.revokeObjectURL(url)
    url = null
    link.removeAttribute("href")
    link.hidden = player.hidden = canvas.hidden = el("Detail").hidden = true
  }
  async function listen(item) {
    stop()
    const seq = playId
    selected = item.taskId
    for (const row of el("Recent").children) row.setAttribute("aria-pressed", String(row.dataset.id === selected))
    el("Title").textContent = item.title
    el("Tip").textContent = "核对原件…"
    try {
      const original = await call("result", { taskId: selected })
      if (seq !== playId || original.taskId !== selected) return
      const chunks = []
      let total = 1, received = 0
      for (let i = 0; i < total; i++) {
        const r = await apiRequest("GET", "/api/artifacts/" + original.artifact + "/chunk/" + i)
        if (seq !== playId) return
        if (i === 0) total = r.total_chunks
        if (!Number.isInteger(total) || total < 1 || total > 1024 || r.total_chunks !== total ||
            r.chunk_index !== i || r.artifact_id !== original.artifact || r.sha256 !== original.sha256 ||
            r.size !== original.size || r.media_type !== "audio/wav") throw Error("invalid chunk")
        const bytes = Uint8Array.from(atob(r.data_b64), t => t.charCodeAt(0))
        received += bytes.length
        if (received > original.size) throw Error("invalid size")
        chunks.push(bytes)
        el("Tip").textContent = "正在读取音频 · " + (i+1) + "/" + total
      }
      const blob = new Blob(chunks, { type:"audio/wav" })
      const buffer = await blob.arrayBuffer()
      const digest = await crypto.subtle.digest("SHA-256", buffer)
      const sha = Array.from(new Uint8Array(digest), x=>x.toString(16).padStart(2,"0")).join("")
      if (sha !== original.sha256 || received !== original.size) throw Error("invalid digest")
      if (seq !== playId) return
      url = URL.createObjectURL(blob)
      player.src = link.href = url
      link.download = selected + ".wav"
      el("Tip").textContent = "原始音频 · WAV"
      el("Detail").onclick = () => syncRoute("task=" + item.taskId)
      link.hidden = player.hidden = el("Detail").hidden = false
      try {
        const pcm = await new OfflineAudioContext(1,1,12000).decodeAudioData(buffer)
        if (seq !== playId) return
        const data = pcm.getChannelData(0), peaks = []
        const width = Math.ceil(data.length/200)
        for (let i=0; i<data.length; i+=width) {
          let peak = 0
          for (let j=i; j<Math.min(i+width,data.length); j++) peak = Math.max(peak,Math.abs(data[j]))
          peaks.push(peak)
        }
        const ctx = canvas.getContext("2d")
        const redraw = () => {
          ctx.clearRect(0,0,1000,160)
          peaks.forEach((peak,i)=>{
            ctx.fillStyle = getComputedStyle(canvas).getPropertyValue(i / peaks.length < player.currentTime/pcm.duration ? "--accent" : "--muted")
            ctx.fillRect(i*5,80-peak*76,3,Math.max(2,peak*152))
          })
        }
        canvas.hidden = false
        player.ontimeupdate = redraw
        redraw()
      } catch { if (seq === playId) canvas.hidden = true }
    } catch {
      if (seq === playId) el("Tip").textContent = "暂时无法核对音频，请重新选择这首歌。"
    }
  }

  async function reload(preferred) {
    const revision = ++version
    clearTimeout(timer)
    if (!visible || busy) return
    locked = true
    check()
    try {
      const [config, receipt, recent] = await Promise.allSettled([call("catalog"),call("status"),call("history")])
      if (revision !== version) return
      spec = config.value
      if (spec) {
        lyrics.maxLength = spec.lyrics
        style.maxLength = spec.style
        const start = seconds.disabled ? Math.min(spec.seconds.max,120) : seconds.value
        Object.assign(seconds, {...spec.seconds, step:1, disabled:false, value:start})
        Object.assign(candidate, spec.candidate)
        Object.assign(seed,spec.seed)
      }
      const state = receipt.value?.status
      locked = !["idle","completed","failed"].includes(state)
      if (state === "running") {
        message("正在生成，可以离开，稍后会查回原任务。")
        timer = setTimeout(() => reload(),5000)
      } else if (locked) message("尚未核对原任务。请刷新，不要重复提交。")
      else if (state === "failed") message("本地引擎未启动，请核对服务状态。")
      else message(spec?.accepting ? "" : "当前安装暂未开放个人歌曲生成，请刷新或检查本地服务。")
      if (!recent.value) {
        el("Recent").textContent = "暂时无法读取最近生成，请刷新。"
        return
      }
      const list = recent.value.tasks
      el("Recent").replaceChildren(...list.map(item => {
        const b = document.createElement("button")
        b.dataset.id = item.taskId
        b.textContent = item.title + (item.duration ? " · " + Math.round(item.duration) + " 秒" : "")
        b.setAttribute("aria-pressed",String(item.taskId === selected))
        b.onclick = () => listen(item)
        return b
      }))
      if (!list.length) el("Recent").textContent = "这里会保留你在个人创作空间生成的歌曲。"
      const first = list.find(item => item.taskId === (preferred || receipt.value?.taskId || selected)) || (!selected && list[0])
      if (first && (!url || first.taskId !== selected)) void listen(first)
    } finally { if (revision === version) check() }
  }

  form.onsubmit = async event => {
    event.preventDefault()
    check()
    if (submit.disabled || !visible) return
    busy = true
    locked = true
    check()
    message("正在核对歌词与生成参数…")
    try {
      const r = await call("submit",{lyrics:lyrics.value, style:style.value, seconds:Number(seconds.value),
        candidate:Number(candidate.value), ...(seed.value ? {seed:Number(seed.value)} : {})})
      busy = false
      if (visible) await reload(r.taskId)
      if (r.status === "busy") message("本地引擎正在处理另一首歌曲，本次未派发，请稍后再试。")
    } catch {
      busy = false
      message("提交未确认，请刷新核对原任务。")
    }
  }
  el("Refresh").onclick = () => reload()
  return {
    show() { if (!visible) { visible = true; void reload() } },
    hide() { if (visible) { visible = false; version++; clearTimeout(timer); stop() } }
  }
}
