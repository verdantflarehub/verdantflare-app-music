function setupWriting(input, counter) {
  const hint = input.ownerDocument.createElement('small')
  hint.className = 'vf-writing-hint'
  hint.setAttribute('role', 'status')
  counter.parentElement.after(hint)
  input.classList.add('write-main')
  let saved = input.value, composing = false, rejected = false
  const count = () => Array.from(input.value).length
  const update = (limit = 5000) => {
    const size = count()
    const cap = Math.min(limit, 5000)
    if (!composing && size <= 5000 && saved !== input.value) {
      saved = input.value
      rejected = false
    }
    counter.textContent = size + '/5000'
    hint.textContent = rejected ? '本次输入超过 5000 字，已保留原文。' :
      size > cap ? '当前上限 ' + cap + ' 字，已超出 ' + (size - cap) + ' 字。' :
      cap < 5000 ? '当前模型最多提交 ' + cap + ' 字' : ''
    hint.classList.toggle('is-error', rejected || size > cap)
    return composing || size > cap
  }
  input.addEventListener('compositionstart', () => { composing = true })
  input.addEventListener('compositionend', () => {
    composing = false
    input.dispatchEvent(new Event('input', { bubbles: true }))
  })
  input.addEventListener('input', () => {
    if (composing) return
    rejected = count() > 5000
    if (rejected) input.value = saved
  }, true)
  update()
  return update
}

function createSongStudio() {
  const el = id => document.getElementById("song" + id)
  const lyrics = el("Lyrics"), style = el("Style"), form = el("Form")
  const seconds = el("Seconds"), seed = el("Seed"), candidate = el("Candidate")
  const player = el("Player"), link = el("Download"), canvas = el("Wave")
  player.setAttribute("controlslist", "nodownload")
  link.onkeydown = event => {
    if (event.key === "Enter" || event.key === " ") {
      event.preventDefault()
      link.click()
    }
  }
  const submit = form.querySelector("[type=submit]")
  const call = (action, args = {}) => sdk.capabilities.call("music.creation", {action, ...args})
  let visible = false, locked = true, busy = false, spec, timer, version = 0, playId = 0, url, selected
  const checkWriting = setupWriting(lyrics, el("Count"))
  // Keep drag state inside the mounted application; no document listeners.
  function setupSplit(desk, form) {
    desk.classList.add('vf-desk')
    form.classList.add('vf-form')
    const grip = desk.ownerDocument.createElement('div')
    grip.className = 'vf-split'
    grip.tabIndex = 0
    grip.setAttribute('role','separator')
    grip.setAttribute('aria-label','调整设置和预览宽度')
    grip.setAttribute('aria-orientation','vertical')
    grip.setAttribute('aria-valuemin','360')
    grip.title = '左右拖动或用方向键调宽，双击等分，Home 恢复，Esc 撤销'
    form.after(grip)
    let drag
    let preferred = 462
    const width = () => form.offsetWidth
    function size(n) {
      const max = Math.max(360, desk.clientWidth - 481)
      const value = Math.min(max, Math.max(360, Math.round(n)))
      desk.style.setProperty('--vf-width', value + 'px')
      grip.setAttribute('aria-valuemax', max)
      grip.setAttribute('aria-valuenow', value)
      return value
    }
    const restore = () => size(preferred)
    const observer = new ResizeObserver(() => {
      // Wujie shares the host viewport; the navigation rail is outside this grid.
      desk.classList.toggle('vf-stacked', desk.offsetWidth < 841)
      if (desk.clientWidth) restore()
    })
    observer.observe(desk)
    grip.onfocus = restore
    grip.onpointerdown=e=>{
      if(e.button!==0||drag)return;
      e.preventDefault();
      grip.focus({preventScroll:true});
      grip.setPointerCapture(e.pointerId);
      drag={id:e.pointerId,x:e.clientX,start:width()};
    };
    grip.onpointermove=e=>{
      if(drag?.id!==e.pointerId)return;
      if(Math.abs(e.clientX-drag.x)<4&&!drag.moved)return;
      drag.moved=true;
      desk.classList.add('vf-drag');
      size(drag.start+e.clientX-drag.x);
    };
    function finish(commit){
      if(!drag)return;
      if(commit&&drag.moved)preferred=width();
      const id=drag.id;
      drag=null;
      desk.classList.remove('vf-drag');
      if(grip.hasPointerCapture(id))grip.releasePointerCapture(id);
      restore();
    }
    grip.onpointerup=e=>{if(drag?.id===e.pointerId)finish(true)};
    grip.onlostpointercapture=grip.onpointercancel=()=>finish(false);
    grip.ondblclick=()=>{preferred=size((desk.clientWidth-1)/2)};
    grip.onkeydown=e=>{
      if(e.key==='Escape'&&drag){e.preventDefault();finish(false);return}
      const keys={ArrowLeft:width()-16,ArrowRight:width()+16,Home:462,Enter:(desk.clientWidth-1)/2};
      if(drag||!Object.hasOwn(keys,e.key))return;
      e.preventDefault();
      preferred=size(keys[e.key]);
    };
  }

  // Native popover: light dismissal, Escape, and no clipping by the scrolling form.
  function bindModels(trigger, popup, search, render) {
    popup.setAttribute('popover', 'auto')
    trigger.setAttribute('aria-expanded', 'false')
    const close = () => { if (popup.matches(':popover-open')) popup.hidePopover() }
    const start = () => {
      const rect = trigger.getBoundingClientRect()
      const viewport = trigger.ownerDocument.documentElement.clientHeight
      const above = rect.top > viewport - rect.bottom && viewport - rect.bottom < 295
      popup.style.left = rect.left + 'px'
      popup.style.width = rect.width + 'px'
      popup.style.top = above ? 'auto' : rect.bottom + 5 + 'px'
      popup.style.bottom = above ? viewport - rect.top + 5 + 'px' : 'auto'
      popup.style.maxHeight = Math.max(115, (above ? rect.top : viewport - rect.bottom) - 16) + 'px'
    }
    trigger.onclick = () => {
      if (popup.matches(':popover-open')) return close()
      search.value = ''
      render()
      popup.showPopover()
      start()
      search.focus({preventScroll:true})
    }
    popup.ontoggle = () => trigger.setAttribute('aria-expanded', String(popup.matches(':popover-open')))
    search.oninput = render
    search.onkeydown = e => {
      if (e.key === 'Enter' || e.key === 'ArrowDown') {
        e.preventDefault()
        popup.querySelector('button')?.focus()
      }
    }
    trigger.closest('.writing-stack').addEventListener('scroll', close)
    return close
  }
  const desk = el("Studio")
  const controls = desk.querySelector('.writing-stack')
  setupSplit(desk, controls.parentElement)
  const trigger = controls.querySelector('.vf-choice')
  const search = controls.querySelector('input[type=search]')
  const optionsBox = controls.querySelector('.vf-menu')
  const closeModels = bindModels(trigger, optionsBox, search, () => {
    const target = optionsBox.querySelector('div')
    target.replaceChildren()
    const term = search.value.trim().toLowerCase()
    for (const item of ["MiniMax Music 3"]) {
      const name = item
      if (!(name + ' 本地').toLowerCase().includes(term)) continue
      const button = desk.ownerDocument.createElement('button')
      button.type = 'button'
      button.setAttribute('aria-pressed', String(true))
      button.append(trigger.firstElementChild.cloneNode(true), name, trigger.lastElementChild.cloneNode(true))
      button.onclick = () => {
        closeModels()
        trigger.focus({preventScroll:true})
      }
      target.append(button)
    }
    if (!target.children.length) target.textContent = '没有匹配的模型或渠道'
  })
  controls.querySelector('.vf-count button').onclick = () => {
    const input = lyrics
    input.value = ''
    input.focus()
    check()
  }
  const message = text => { el("Message").textContent = text }
  let manualSeconds = false
  function syncLimit(submitting = false) {
    if (!spec) return true
    // Lyrics may mention time. Only an explicit ceiling in the style is actionable.
    const limits = new Set()
    const text = style.value.normalize('NFKC').replace(/“[^”]*”|「[^」]*」|"[^"]*"/gu, ' ')
    const bound = /(?:最长|时长上限|最多|不超过|至多|上限|at most|max(?:imum)?(?: duration)?)\s*(?:为|是|:)?\s*(\d+(?:\.\d+)?)\s*(分钟?|秒钟?|s(?:ec(?:onds?)?)?\b|min(?:utes?)?\b)/gi
    for (const part of text.split(/[,。;!?\n]/u)) {
      if (/不要限制|不限|或|任选|歌词|唱出|前奏|尾奏|间奏|副歌|主歌|鼓点|淡出|淡入/.test(part)) continue
      for (const match of part.matchAll(bound)) {
        const minutes = /^(分|m)/i.test(match[2])
        const tail = part.slice(match.index + match[0].length).trimStart()
        const extra = minutes && tail.match(/^(\d{1,2})\s*秒/)
        if (/^(?:至|到|[-~—–])/.test(tail)) continue
        limits.add(Number(match[1]) * (minutes ? 60 : 1) + (extra ? Number(extra[1]) : 0))
      }
    }
    const limit = limits.size === 1 ? [...limits][0] : undefined
    const {min, max} = spec.seconds
    const supported = Number.isInteger(limit) && limit >= min && limit <= max
    if (!manualSeconds) seconds.value = supported ? limit : Math.max(min, Math.min(max, 120))
    if (!submitting || limit === undefined) return true
    if (!supported) {
      style.setCustomValidity('风格要求上限 ' + limit + ' 秒。当前模型支持 ' + min + ' 至 ' + max + ' 秒的整数。')
      style.reportValidity()
      style.setCustomValidity('')
      return false
    }
    return Number(seconds.value) === limit ||
      confirm('风格要求最长 ' + limit + ' 秒，已选 ' + seconds.value + ' 秒。确定按手动选择生成？取消可返回修改。')
  }
  seconds.oninput = () => { manualSeconds = true }
  const quoteBox = el("Quote"), cancelQuote = el("Cancel")
  let review, epoch = 0
  function draft() {
    return { lyrics:lyrics.value, style:style.value, seconds:Number(seconds.value),
      candidate:Number(candidate.value), ...(seed.value ? {seed:Number(seed.value)} : {}) }
  }
  function clearReview() {
    epoch++
    review = undefined
  }
  cancelQuote.onclick = () => { clearReview(); check(); submit.focus() }
  function check() {
    syncLimit()
    if (review && review.key !== JSON.stringify(draft())) clearReview()
    const state = review?.status
    const pending = state === 'checking' || state === 'preparing'
    cancelQuote.hidden = !review || state === 'preparing'
    quoteBox.hidden = !review?.lines?.length
    quoteBox.dataset.warning = String(!!review?.uncertain || state === 'error')
    quoteBox.textContent = review?.lines?.join('\n') || ''
    submit.textContent = busy ? '提交中…' : state === 'checking' ? '查询中…' :
      state === 'preparing' ? '准备中…' : state === 'needsSpace' ? '准备创作空间' :
      state === 'error' ? '重新查询' : state !== 'quoted' ? '查看预计消耗' :
      review.uncertain ? '接受未知费用并生成' : '确认生成'
    const tooLong = checkWriting(spec?.lyrics)
    document.getElementById("styleCount").textContent = style.value.length + (spec ? " / " + spec.style : "")
    for (const preset of el("Presets").children) preset.setAttribute('aria-pressed', String(seconds.value === preset.value))
    el("Duration").textContent = spec ? seconds.value + " 秒" : "—"
    el("Summary").textContent = spec ? "1 首 · 最长 " + seconds.value + " 秒" : "等待读取规格"
    submit.disabled = locked || busy || pending || !spec?.accepting || !lyrics.value.trim() || !style.value.trim() ||
      tooLong || style.value.length > spec.style || !form.checkValidity()
  }
  form.oninput = () => { clearReview(); check() }
  function stop() {
    playId++
    link.onclick = null
    player.ontimeupdate = null
    player.pause()
    player.removeAttribute("src")
    player.load()
    if (url) URL.revokeObjectURL(url)
    url = null
    link.removeAttribute("href")
    link.hidden = player.hidden = canvas.hidden = el("Detail").hidden = true
  }
  const songName = item => (item.title || '').replace(/^[\da-f]{8}-(?:[\da-f]{4}-){3}[\da-f]{12}\s*·\s*/i,'') || '个人歌曲'
  async function listen(item) {
    stop()
    const seq = playId
    selected = item.taskId
    for (const row of el("Recent").children) row.setAttribute("aria-pressed", String(row.dataset.id === selected))
    el("Title").textContent = songName(item)
    el("Tip").textContent = "核对原件…"
    try {
      const original = await call("result", { taskId: selected })
      if (seq !== playId || original.taskId !== selected) return
      const task = {id: selected, project: original.projectId}
      const stem = {
        artifact_id: original.artifact, sha256: original.sha256, size: original.size, media_type: "audio/wav"
      }
      const blob = await readTrackBlob(task, stem)
      if (seq !== playId) return
      const buffer = await blob.arrayBuffer()
      if (seq !== playId) return
      url = URL.createObjectURL(blob)
      player.src = url
      let checking = false
      link.onclick = async event => {
        event.preventDefault()
        if (checking || seq !== playId || !visible || !isPageActive) return
        checking = true
        try {
          await checkTrackAccess(task, stem)
          if (seq !== playId || !visible || !isPageActive) return
          const save = document.createElement("a")
          save.href = url
          save.download = task.id + ".wav"
          save.click()
        } catch {
          if (seq === playId) {
            stop()
            el("Tip").textContent = "暂时无法核对音频，请重新选择这首歌。"
          }
        } finally {
          checking = false
        }
      }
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
        canvas.onclick = event => {
          if (Number.isFinite(player.duration)) player.currentTime = player.duration * Math.min(1,Math.max(0,event.offsetX / canvas.clientWidth))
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
    clearReview()
    const revision = ++version
    clearTimeout(timer)
    if (!visible || busy) return
    locked = true
    check()
    try {
      const [config, receipt, recent] = await Promise.allSettled([call("catalog"),call("status"),call("history")])
      if (revision !== version) return
      spec = config.value
      closeModels()
      trigger.disabled = !spec
      trigger.querySelector('b').textContent = spec ? "MiniMax Music 3" : "暂无模型"
      el("Presets").replaceChildren()
      if (spec) {
        style.maxLength = spec.style
        const start = seconds.disabled ? Math.min(spec.seconds.max,120) : seconds.value
        Object.assign(seconds, {...spec.seconds, step:1, disabled:false, value:start})
        Object.assign(candidate, spec.candidate)
        Object.assign(seed,spec.seed)
        const {min, max} = spec.seconds
        const durations = [60,120,180].filter(n => min <= n && n <= max)
        for (const n of durations.length ? durations : new Set([min,max])) {
          const preset = desk.ownerDocument.createElement('button')
          preset.type = 'button'
          preset.value = n
          preset.textContent = n + ' 秒'
          preset.onclick = () => {
            manualSeconds = true
            seconds.value = n
            check()
          }
          el("Presets").append(preset)
        }
      }
      const state = receipt.value?.status
      const denied = [config, receipt].map(result => result.reason?.code || result.reason?.message)
      locked = !["idle","completed","failed"].includes(state)
      if (denied.includes('SESSION_EXPIRED') || denied.includes('SESSION_REVOKED')) {
        stop()
        locked = true
        message('应用会话已失效，请重新打开应用。')
        return
      } else if (denied.includes('CAPABILITY_DENIED')) {
        stop()
        locked = true
        message('当前应用未获创作授权，请联系管理员检查应用配置。')
        return
      } else if (state === "running") {
        message("正在生成，可以离开，稍后会查回原任务。")
        timer = setTimeout(() => reload(),5000)
      } else if (locked) message("尚未核对原任务。请刷新，不要重复提交。")
      else if (state === "failed") message("本地引擎未启动，请核对服务状态。")
      else message(spec?.accepting ? "" : "当前安装暂未开放个人歌曲生成，请刷新或检查本地服务。")
      if (!recent.value) {
        stop()
        el("Recent").textContent = "暂时无法读取最近生成，请刷新。"
        return
      }
      const list = recent.value.tasks
      if (selected && !list.some(item => item.taskId === selected)) {
        stop()
        selected = null
      }
      el("Recent").replaceChildren(...list.map(item => {
        const b = document.createElement("button")
        b.dataset.id = item.taskId
        b.textContent = songName(item) + (item.duration ? " · " + Math.round(item.duration) + " 秒" : "")
        b.setAttribute("aria-pressed",String(item.taskId === selected))
        b.onclick = () => listen(item)
        return b
      }))
      if (!list.length) el("Recent").textContent = "生成的歌曲会在这里显示。"
      const first = list.find(item => item.taskId === (preferred || receipt.value?.taskId || selected)) || (!selected && list[0])
      if (first && (!url || first.taskId !== selected)) void listen(first)
    } finally { if (revision === version) check() }
  }

  form.onsubmit = async event => {
    event.preventDefault()
    check()
    if (submit.disabled || !visible) return
    const args = draft()
    if (review?.status !== 'quoted') {
      const preparing = review?.status === 'needsSpace'
      const key = JSON.stringify(args), current = ++epoch
      review = { key, status: preparing ? 'preparing' : 'checking' }
      check()
      try {
        const result = preparing ? await call('prepareSpace') : await call('quote', args)
        if (!visible || current !== epoch || key !== JSON.stringify(draft())) return
        if (preparing && result.status === 'ready') clearReview()
        else if (result.status === 'needsSpace') {
          review = { key, status:'needsSpace', lines:['请先准备个人创作空间，此操作不会生成歌曲。'] }
        } else if (result.status === 'quoted' && typeof result.projectId === 'string' && result.projectId.trim() &&
            Array.isArray(result.lines) && result.lines.length && result.lines.every(line => typeof line === 'string' && line.trim()) &&
            typeof result.uncertain === 'boolean') {
          review = { key, status:'quoted', projectId:result.projectId, lines:result.lines, uncertain:result.uncertain }
        } else throw Error('INVALID_QUOTE')
      } catch {
        if (visible && current === epoch) review = { key, status:'error', lines:['无法取得报价，已保留歌词和设置。请刷新核对原任务或重新查询。'] }
      } finally { if (visible) check() }
      return
    }
    if (!syncLimit(true)) return
    const projectId = review.projectId
    clearReview()
    busy = true
    locked = true
    check()
    message("正在核对歌词与生成参数…")
    try {
      const r = await call("submit", { ...args, projectId })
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
    start(trigger, open) {
      if (!(lyrics.value || style.value || manualSeconds || seed.value)) return open()
      const dialog = trigger.ownerDocument.createElement('dialog')
      dialog.className = 'media-draft'
      dialog.setAttribute('aria-label', '创建音乐')
      dialog.innerHTML = `<form method="dialog">
        <strong>创建音乐</strong><button value="cancel" aria-label="关闭">×</button>
        <p>新建会替换当前草稿，已有作品会保留。</p>
        <footer><button value="new">确认新建</button><button value="resume" autofocus>继续草稿</button></footer>
      </form>`
      dialog.onclose = () => {
        dialog.remove()
        if (dialog.returnValue === 'new') {
          form.reset()
          manualSeconds = false
          seconds.disabled = true
          checkWriting()
        } else if (dialog.returnValue !== 'resume') return
        open()
      }
      trigger.after(dialog)
      dialog.showModal()
    },
    show() { if (!visible) { visible = true; void reload() } },
    hide() { if (visible) { clearReview(); closeModels(); visible = false; version++; clearTimeout(timer); stop() } }
  }
}
