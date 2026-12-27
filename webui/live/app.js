(() => {
  "use strict";

  const $ = (id) => document.getElementById(id);
  const els = {
    dot: $("dot"),
    connText: $("connText"),
    batteryRing: $("batteryRing"),
    batteryVal: $("batteryVal"),
    chargeTag: $("chargeTag"),
    tempVal: $("tempVal"),
    tiltVal: $("tiltVal"),
    modeVal: $("modeVal"),
    emotionBadge: $("emotionBadge"),
    vitals: $("vitals"),
    vitalsStory: $("vitalsStory"),
    vitalsToggle: $("vitalsToggle"),
    thoughts: $("thoughts"),
    thoughtCount: $("thoughtCount"),
    dialogueThread: $("dialogueThread"),
    dialogueEmpty: $("dialogueEmpty"),
    dialogueStatus: $("dialogueStatus"),
    userTurn: $("userTurn"),
    userTurnTime: $("userTurnTime"),
    userTurnText: $("userTurnText"),
    herTurn: $("herTurn"),
    herTurnTime: $("herTurnTime"),
    streamNext: $("streamNext"),
    streamNextText: $("streamNextText"),
    streamJump: $("streamJump"),
    streamMood: $("streamMood"),
    streamMoodNote: $("streamMoodNote"),
    streamWeather: document.querySelector(".stream-weather"),
    speechText: $("speechText"),
    speechBox: document.querySelector(".speech"),
    sayInput: $("sayInput"),
    send: $("send"),
    mic: $("mic"),
    ttsToggle: $("ttsToggle"),
    continuousToggle: $("continuousToggle"),
    voiceSelect: $("voiceSelect"),
    previewVoice: $("previewVoice"),
    autonomyDetail: $("autonomyDetail"),
    toast: $("toast"),
    avatarFallback: $("avatarFallback"),
    avatarRetry: $("avatarRetry"),
    freezeVitals: $("freezeVitals"),
    pcAsk: $("pcAsk"),
    pcAskTitle: $("pcAskTitle"),
    pcAskDetail: $("pcAskDetail"),
    pcAskAllow: $("pcAskAllow"),
    pcAskAllowTask: $("pcAskAllowTask"),
    pcAskDeny: $("pcAskDeny"),
    pcBusy: $("pcBusy"),
    pcBusyText: $("pcBusyText"),
    pcStop: $("pcStop"),
    presence: $("presence"),
    presenceText: $("presenceText"),
    peerPresence: $("peerPresence"),
    peerText: $("peerText"),
    memoryThemes: $("memoryThemes"),
    memoryRefresh: $("memoryRefresh"),
    memoryManage: $("memoryManage"),
    memoryUndo: $("memoryUndo"),
    memoryMeta: $("memoryMeta"),
    memoryThemeList: $("memoryThemeList"),
    memoryDream: $("memoryDream"),
    memoryDreamMeta: $("memoryDreamMeta"),
    memoryDreamText: $("memoryDreamText"),
    memoryGlobalSearch: $("memoryGlobalSearch"),
    memoryOverlay: $("memoryOverlay"),
    memoryDrawerTitle: $("memoryDrawerTitle"),
    memoryDrawerSub: $("memoryDrawerSub"),
    memoryDrawerClose: $("memoryDrawerClose"),
    memoryDrawerList: $("memoryDrawerList"),
    memoryDrawerStatus: $("memoryDrawerStatus"),
    memoryDrawerMore: $("memoryDrawerMore"),
    memoryDrawerSearch: $("memoryDrawerSearch"),
    memoryDrawerSearchClear: $("memoryDrawerSearchClear"),
    memoryDrawerEmotions: $("memoryDrawerEmotions"),
    memoryDrawerThemes: $("memoryDrawerThemes"),
    memoryDrawerRange: $("memoryDrawerRange"),
    memoryDrawerSort: $("memoryDrawerSort"),
    memoryDrawerExport: $("memoryDrawerExport"),
    innerCard: $("innerCard"),
    innerStateLabel: $("innerStateLabel"),
    innerMoodLabel: $("innerMoodLabel"),
    innerThoughtText: $("innerThoughtText"),
    innerThoughtMeta: $("innerThoughtMeta"),
  };

  const liveState = (window.NLB_LIVE = window.NLB_LIVE || {
    body: null,
    vitals: null,
    emotion: null,
    thought: null,
    speech: null,
    lastUserAt: 0,
    lastUserText: "",
  });

  // 右栏「当前对话」：只保留此刻这一轮，不展示历史意识流。
  const dialogueState = {
    user: null,   // { text, ts(秒) }
    her: null,    // { text, ts(秒) }
    waiting: false,
  };
  const innerState = {
    text: "",
    ts: 0,
    kind: "thought",
  };

  let telemetryFrozen = false;
  // 断线重连/刷新时服务端会补一段历史，用时间戳+文本去重，避免同一条念头画两遍
  const seenTimeline = new Set();
  let lastProactiveText = "";
  let lastProactiveStamp = 0;
  function rememberTimeline(key) {
    if (seenTimeline.size > 200) seenTimeline.clear();
    seenTimeline.add(key);
    return key;
  }

  const VITALS = [
    ["viability", "生存", "身体能量够不够"],
    ["integrity", "完整", "内在是否安稳"],
    ["affiliation", "归属", "有没有被陪伴"],
    ["competence", "胜任", "能否掌控当下"],
    ["exploration", "探索", "好奇心有没有被点亮"],
  ];

  const MOODS = {
    SEEKING: ["探索", "seeking"],
    RAGE: ["愤怒", "rage"],
    FEAR: ["恐惧", "fear"],
    LUST: ["渴望", "seeking"],
    CARE: ["关切", "care"],
    PANIC: ["焦虑", "panic"],
    PLAY: ["玩耍", "play"],
    SORROW: ["低落", "fear"],
    GRIEF: ["悲伤", "fear"],
    JOY: ["愉悦", "play"],
    HAPPY: ["愉快", "play"],
    TRUST: ["信任", "care"],
    SURPRISE: ["惊讶", "seeking"],
    DISGUST: ["厌恶", "rage"],
    ANGER: ["愤怒", "rage"],
  };

  // 天气卡里的一句“体感注脚”，让情绪词不只是干巴巴一个标签
  const MOOD_NOTES = {
    seeking: "好奇心在牵引，想靠近新东西",
    rage: "边界被触碰，防御回路升高",
    fear: "威胁评估拉响，注意力收窄",
    care: "想靠近、想照顾眼前的人",
    panic: "归属感发紧，渴望被回应",
    play: "能量轻快，愿意探索和玩",
  };
  const CALM_NOTE = "呼吸平稳，感知向外打开";
  const CALM_MOOD = "calm";

  let ws = null;
  let reconnectTimer = null;
  let toastTimer = null;
  let thoughtCount = 0;
  let memoryPayload = null;
  let memoryManageMode = false;
  let memoryShowHidden = false;
  let memoryEditBusy = false;
  let memoryDrawerTopic = "";
  let memoryDrawerMode = "theme";
  let memoryDrawerOffset = 0;
  let memoryDrawerTotal = 0;
  let memoryDrawerBusy = false;
  let memoryDrawerRequestId = 0;
  let memoryDrawerController = null;
  let memoryDrawerQuery = "";
  let memoryDrawerEmotion = "";
  let memoryDrawerTheme = "";
  let memoryDrawerRange = "all";
  let memoryDrawerSort = "time";
  let memoryDrawerLastDate = "";
  let memoryDrawerLoaded = false;
  let memoryExportBusy = false;
  let memoryDrawerSearchTimer = null;

  /* ── 稳态条 ── */
  const vitalEls = {};
  for (const [key, label, descText] of VITALS) {
    const row = document.createElement("div");
    row.className = "vital";
    row.title = descText || label;
    const top = document.createElement("div");
    top.className = "vital-top";
    const name = document.createElement("span");
    name.textContent = label;
    const value = document.createElement("b");
    value.textContent = "--";
    top.append(name, value);
    const bar = document.createElement("div");
    bar.className = "bar";
    const fill = document.createElement("i");
    bar.appendChild(fill);
    const desc = document.createElement("small");
    desc.className = "vital-desc";
    desc.textContent = descText || "";
    row.append(top, bar, desc);
    els.vitals.appendChild(row);
    vitalEls[key] = { row, fill, value };
  }

  function clamp(n, lo, hi) {
    return Math.max(lo, Math.min(hi, n));
  }

  function num(v, fallback = 0) {
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  }

  function cleanText(raw) {
    let s = String(raw || "");
    // 模型偶尔把工具调用当正文吐出来（<tool_call> / < | DSML | invoke>）。
    // 从第一个标记起整段截掉——后面剩下的只是参数碎片，不是她想说的话。
    const leak = s.search(/<[^>]*(?:tool_call|tool_calls|DSML|invoke)[^>]*>/i);
    if (leak >= 0) s = s.slice(0, leak);
    return s
      .replace(/<think[^>]*>[\s\S]*?<\/think>/gi, " ")
      .replace(/<[^>]*(?:tool_call[s]?|DSML|invoke|parameter|think)[^>]*>/gi, " ")
      .replace(/[<＜]?\s*[|｜]\s*DSML\s*[|｜][^>]*[>＞]/gi, " ")
      .replace(/```[\s\S]*?```/g, "")
      .replace(/[*`#]/g, "")
      .replace(/\s{2,}/g, " ")
      .trim();
  }

  // 模型有时会在独白/回复开头加 [内部想法]、【心声】、内心独白： 等标记，展示前剥掉
  function cleanThoughtText(raw) {
    let s = cleanText(raw);
    for (let i = 0; i < 2; i++) {
      s = s.replace(/^(?:[\[【(（]\s*(?:内部想法|内心想法|内心独白|心声|心理活动|自言自语|独白)\s*[\]】)）]\s*[:：]?\s*|(?:内部想法|内心想法|内心独白|心声|心理活动|自言自语)\s*[:：]\s*)/, "").trim();
    }
    return s;
  }

  function normMemoryKey(text) {
    return String(text || "").toLowerCase().replace(/[\s\p{P}\p{S}]+/gu, "");
  }

  function bigramJaccard(a, b) {
    if (a.length < 3 || b.length < 3) return 0;
    const gramsA = new Set();
    const gramsB = new Set();
    for (let i = 0; i < a.length - 1; i += 1) gramsA.add(a.slice(i, i + 2));
    for (let i = 0; i < b.length - 1; i += 1) gramsB.add(b.slice(i, i + 2));
    if (!gramsA.size || !gramsB.size) return 0;
    let inter = 0;
    gramsA.forEach((g) => { if (gramsB.has(g)) inter += 1; });
    return inter / (gramsA.size + gramsB.size - inter);
  }

  function dedupeSentenceParts(candidates, maxCount = 2) {
    const kept = [];
    const keptKeys = [];
    for (const raw of candidates) {
      const piece = String(raw || "").trim().replace(/^[…\.。、，,;；:\s]+|[，,、\s]+$/g, "");
      if (!piece) continue;
      const key = normMemoryKey(piece);
      if (key.length < 2) continue;
      let dup = false;
      for (const prevKey of keptKeys) {
        if (key === prevKey) { dup = true; break; }
        if (key.length >= 8 && prevKey.includes(key)) { dup = true; break; }
        if (prevKey.length >= 8 && key.includes(prevKey)) { dup = true; break; }
        if (key.length >= 6 && bigramJaccard(key, prevKey) >= 0.62) { dup = true; break; }
      }
      if (dup) continue;
      kept.push(piece);
      keptKeys.push(key);
      if (kept.length >= maxCount) break;
    }
    return kept;
  }

  function joinMemorySentences(parts) {
    return parts.reduce((acc, part) => {
      if (!acc) return part;
      return acc + (/[。！？!?…；;，,、]$/.test(acc) ? "" : "；") + part;
    }, "");
  }

  function prettyMemoryText(raw, maxSentences = 2) {
    let s = cleanText(raw);
    // 记忆原文里带着 [aloud] / [mutter] 这类来源标记，展示前去掉，读起来更像一句人话
    s = s.replace(/\[(?:aloud|mutter|thought|whisper|speech|say|response|auto|proactive)\]/gi, " ");
    s = s.replace(/\s+/g, " ").trim();
    s = s.replace(/([。！？!?])[；;]\s*(?:…+|\.{3,})\s*/g, "$1");
    s = s.replace(/([。！？!?])[；;]\s*/g, "$1");
    s = s.replace(/；\s*…+/g, "。");
    s = s.replace(/…{2,}/g, "…");
    const pieces = s.match(/[^。！？!?；;\n]+[。！？!?…]*[。！？!?]?/g) || [];
    const cleaned = pieces
      .map((p) => p.replace(/[…\s]+/g, "…").replace(/([。！？!?])$/, "$1").trim())
      .map((p) => p.replace(/…+$/, (m) => (p.endsWith("。") ? "" : m)));
    const deduped = dedupeSentenceParts(cleaned, maxSentences);
    if (!deduped.length) {
      const fallback = dedupeSentenceParts([s], 1);
      return fallback.length ? fallback[0] : "";
    }
    return joinMemorySentences(deduped).replace(/。；/g, "。");
  }

  // 朗读只取前一两句：回复偶尔会带上一整段独白，全念完要四十秒，
  // 连续对话就没法接了。界面里仍然保留完整文字。
  function speechExcerpt(text, limit) {
    const body = cleanText(text);
    if (!body || body.length <= limit) return body;
    const pieces = body.match(/[^。！？!?；;\n]+[。！？!?；;]?/g) || [];
    let out = "";
    for (const piece of pieces) {
      if (out.length + piece.length > limit) break;
      out += piece;
    }
    if (!out) {
      const cut = body.slice(0, limit);
      const lastStop = Math.max(
        cut.lastIndexOf("。"),
        cut.lastIndexOf("！"),
        cut.lastIndexOf("？"),
        cut.lastIndexOf("，"),
      );
      out = lastStop > 20 ? cut.slice(0, lastStop + 1) : cut;
    }
    return out.trim().replace(/[，、；;]$/, "") + "…";
  }


  function moodOf(payload) {
    let v = payload && (payload.dominant_emotion || payload.dominant || payload.emotion);
    if (v && typeof v === "object") {
      v = v.value || v.name || v.circuit || v.type;
    }
    return v ? String(v).toUpperCase() : "";
  }

  function setMood(name) {
    const mood = MOODS[name] || null;
    const key = mood ? mood[1] : "";
    document.body.dataset.mood = key || CALM_MOOD;
    els.emotionBadge.textContent = mood ? mood[0] : "平静";
    els.emotionBadge.dataset.mood = key;
    if (els.streamMood) {
      els.streamMood.textContent = mood ? mood[0] : "平静";
      els.streamMood.dataset.mood = key;
    }
    if (els.streamWeather) {
      els.streamWeather.dataset.mood = key || CALM_MOOD;
    }
    if (els.streamMoodNote) {
      els.streamMoodNote.textContent = (key && MOOD_NOTES[key]) || CALM_NOTE;
    }
    renderInnerCard();
  }

  function innerRelativeTime(stampMs) {
    if (!Number.isFinite(stampMs) || stampMs <= 0) return "刚刚";
    const diffSec = Math.max(0, Math.round((Date.now() - stampMs) / 1000));
    if (diffSec < 10) return "刚刚";
    if (diffSec < 60) return `${diffSec} 秒前`;
    const min = Math.floor(diffSec / 60);
    if (min < 60) return `${min} 分钟前`;
    const hour = Math.floor(min / 60);
    if (hour < 24) return `${hour} 小时前`;
    return "早些时候";
  }

  function renderInnerCard() {
    if (!els.innerCard) return;
    const speaking = document.body.classList.contains("speaking") ||
      Boolean(els.speechText && els.speechText.classList.contains("speaking"));
    const listening = Boolean(els.mic && els.mic.classList.contains("listening"));
    const transcribing = Boolean(els.mic && els.mic.classList.contains("transcribing"));
    const waiting = Boolean(dialogueState.waiting);
    const mode = speaking ? "speaking" : listening ? "listening" : transcribing ? "transcribing" : waiting ? "thinking" : "idle";
    els.innerCard.dataset.state = mode;
    if (els.innerStateLabel) {
      els.innerStateLabel.textContent = speaking
        ? "正在开口说话"
        : listening
          ? "正在听你说话"
          : transcribing
            ? "正在听懂你的话"
            : waiting
              ? "正在想你刚说的话"
              : "安静思考中";
    }
    if (els.innerMoodLabel) {
      const moodName = (els.emotionBadge && els.emotionBadge.textContent.trim()) || "平静";
      els.innerMoodLabel.textContent = `此刻情绪 · ${moodName}`;
    }
    const moodKey = document.body.dataset.mood || CALM_MOOD;
    const fallbackNote = (moodKey && MOOD_NOTES[moodKey]) || CALM_NOTE;
    if (els.innerThoughtText) {
      const text = innerState.text ? cleanThoughtText(innerState.text) : "";
      els.innerThoughtText.textContent = text
        ? (text.length > 170 ? text.slice(0, 168).trim() + "…" : text)
        : `情绪体感：${fallbackNote}。`;
    }
    if (els.innerThoughtMeta) {
      if (!innerState.text) {
        els.innerThoughtMeta.textContent = "内心独白 · 还没捕捉到新的心声";
      } else if (innerState.kind === "murmur") {
        const tag = speaking ? "正在小声自语 · 不是对你说" : "小声自语 · 说给自己听";
        els.innerThoughtMeta.textContent = `${tag} · ${innerRelativeTime(innerState.ts)}`;
      } else {
        els.innerThoughtMeta.textContent = `内心独白 · 未说出口 · ${innerRelativeTime(innerState.ts)}`;
      }
    }
  }

  /* ── 当前对话（右栏只显示这一轮） ── */
  function dialogueTs(value) {
    const n = Number(value);
    if (!Number.isFinite(n) || n <= 0) return Date.now() / 1000;
    return n > 1e12 ? n / 1000 : n;
  }

  function dialogueClock(ts) {
    const ms = Number(ts) * 1000;
    if (!Number.isFinite(ms) || ms <= 0) return "此刻";
    const d = new Date(ms);
    if (Number.isNaN(d.getTime())) return "此刻";
    const now = new Date();
    const hm = d.toLocaleTimeString("zh-CN", { hour12: false, hour: "2-digit", minute: "2-digit" });
    if (d.toDateString() === now.toDateString()) return hm;
    return `${d.getMonth() + 1}/${d.getDate()} ${hm}`;
  }

  function renderDialogue() {
    if (!els.dialogueThread) return;
    const user = dialogueState.user ? cleanText(dialogueState.user.text) : "";
    const her = dialogueState.her ? cleanText(dialogueState.her.text) : "";
    const waiting = Boolean(dialogueState.waiting && user);

    if (els.dialogueEmpty) els.dialogueEmpty.hidden = Boolean(user || her || waiting);

    if (els.userTurn) {
      els.userTurn.hidden = !user;
      if (user) {
        if (els.userTurnText) els.userTurnText.textContent = user;
        if (els.userTurnTime) {
          els.userTurnTime.textContent = dialogueState.user.ts ? dialogueClock(dialogueState.user.ts) : "";
        }
      }
    }

    if (els.herTurn) {
      els.herTurn.hidden = !(her || waiting);
      els.herTurn.dataset.state = waiting ? "waiting" : "ready";
      if (waiting) {
        if (els.speechText) els.speechText.textContent = "她在想你说的话…";
        if (els.herTurnTime) els.herTurnTime.textContent = "正在想";
      } else if (her) {
        if (els.speechText) els.speechText.textContent = her;
        if (els.herTurnTime) {
          els.herTurnTime.textContent = dialogueState.her.ts ? dialogueClock(dialogueState.her.ts) : "此刻";
        }
      } else {
        if (els.speechText) els.speechText.textContent = "还没开口。";
        if (els.herTurnTime) els.herTurnTime.textContent = "此刻";
      }
    }

    if (els.dialogueStatus) {
      els.dialogueStatus.textContent = waiting ? "等她回应" : "此刻";
      els.dialogueStatus.dataset.tone = waiting ? "waiting" : "idle";
    }
    if (els.dialogueThread) els.dialogueThread.scrollTop = 0;
    renderInnerCard();
  }

  function setDialogueUser(text, ts) {
    const body = cleanText(text);
    if (!body) return;
    dialogueState.user = { text: body, ts: dialogueTs(ts) };
    // 新的一轮开始：上一句她的话先收起，换成“正在想”
    dialogueState.her = null;
    dialogueState.waiting = true;
    renderDialogue();
  }

  function cancelDialogueUser(text) {
    if (!dialogueState.user) return;
    if (text && dialogueState.user.text !== cleanText(text)) return;
    dialogueState.user = null;
    dialogueState.waiting = false;
    renderDialogue();
  }

  function setDialogueHer(text, ts, opts = {}) {
    const body = cleanThoughtText(text);
    if (!body) return;
    const when = dialogueTs(ts);
    // 很久以前的那句“你”和一次主动自言自语不是同一轮，不硬拼在一起
    if (opts.response === false && dialogueState.user && when - dialogueState.user.ts > 150) {
      dialogueState.user = null;
    }
    dialogueState.her = { text: body, ts: when };
    dialogueState.waiting = false;
    renderDialogue();
  }

  function setConn(state) {
    els.dot.classList.toggle("on", state === "online");
    els.dot.classList.toggle("off", state === "offline");
    els.connText.textContent =
      state === "online" ? "已连接 · 她在呼吸" : state === "offline" ? "连接断开，重连中…" : "连接中…";
  }

  function toast(text, duration = 2600) {
    els.toast.textContent = text;
    els.toast.classList.add("show");
    clearTimeout(toastTimer);
    toastTimer = setTimeout(() => els.toast.classList.remove("show"), duration);
  }

  function moodLabel(emotion) {
    const key = String(emotion || "").toUpperCase();
    const mood = MOODS[key];
    return mood ? mood[0] : (emotion || "平静");
  }

  function renderMemoryThemes(data) {
    if (!els.memoryThemes || !els.memoryThemeList) return;
    memoryPayload = data && Array.isArray(data.themes) ? data : null;
    if (els.memoryUndo) {
      const canUndo = Boolean(memoryPayload && memoryPayload.can_undo);
      els.memoryUndo.hidden = !canUndo;
      els.memoryUndo.disabled = !canUndo;
    }
    const allThemes = memoryPayload ? memoryPayload.themes : [];
    if (!allThemes.length) {
      els.memoryThemes.hidden = true;
      return;
    }
    els.memoryThemes.hidden = false;
    const visibleThemes = allThemes.filter((theme) => !theme.hidden);
    const hiddenThemes = allThemes.filter((theme) => theme.hidden);
    if (!hiddenThemes.length) memoryShowHidden = false;
    const shownThemes = memoryShowHidden ? visibleThemes.concat(hiddenThemes) : visibleThemes;
    const maxCount = Math.max(...shownThemes.map((t) => Number(t.count) || 0), 1);
    const list = document.createElement("div");
    for (const theme of shownThemes) {
      const count = Number(theme.count) || 0;
      const wrapper = document.createElement("div");
      wrapper.className = theme.hidden ? "memory-theme is-hidden" : "memory-theme";

      const item = document.createElement("button");
      item.type = "button";
      item.className = "memory-item";
      item.setAttribute("aria-expanded", "false");
      item.title = "点击展开代表记忆";

      const label = document.createElement("b");
      label.textContent = theme.label || "未命名主题";

      const meta = document.createElement("span");
      const flags = [
        theme.pinned ? "置顶" : "",
        theme.hidden ? "已隐藏" : "",
        theme.custom_label ? "自定义名" : "",
      ].filter(Boolean);
      meta.textContent = `${count} 次 · ${moodLabel(theme.dominant_emotion)}${flags.length ? " · " + flags.join(" · ") : ""}`;

      const summary = document.createElement("small");
      summary.textContent = theme.hidden
        ? "已隐藏，不参与当前意识流提示"
        : prettyMemoryText(theme.summary || "");

      const bar = document.createElement("span");
      bar.className = "memory-bar";
      bar.setAttribute("aria-hidden", "true");
      const fill = document.createElement("i");
      fill.style.width = `${Math.max(8, Math.round((count / maxCount) * 100))}%`;
      bar.appendChild(fill);

      const detail = document.createElement("span");
      detail.className = "memory-detail";
      const reps = Array.isArray(theme.representatives) ? theme.representatives : [];
      detail.textContent = reps.length
        ? reps.slice(0, 3).map((text) => `· ${prettyMemoryText(text)}`).join("\n")
        : prettyMemoryText(theme.summary || "");

      item.append(label, meta, summary, bar, detail);
      item.addEventListener("click", () => {
        const open = !item.classList.contains("open");
        item.classList.toggle("open", open);
        item.setAttribute("aria-expanded", String(open));
      });

      wrapper.appendChild(item);
      if (theme.topic) {
        const tools = document.createElement("div");
        tools.className = "memory-tools";
        const makeTool = (text, action) => {
          const button = document.createElement("button");
          button.type = "button";
          button.className = "memory-tool";
          button.textContent = text;
          button.addEventListener("click", action);
          return button;
        };
        const all = makeTool(`全部 ${count}`, () => openMemoryDrawer(theme));
        all.classList.add("memory-all");
        tools.appendChild(all);
        if (memoryManageMode) {
          tools.append(
            makeTool("改名", () => renameMemoryTheme(theme)),
            makeTool(theme.pinned ? "取消置顶" : "置顶", () => patchMemoryTheme(
              theme.topic,
              { pinned: !theme.pinned },
              theme.pinned ? "已取消置顶" : "主题已置顶",
            )),
            makeTool(theme.hidden ? "恢复" : "隐藏", () => patchMemoryTheme(
              theme.topic,
              { hidden: !theme.hidden },
              theme.hidden ? "主题已恢复" : "主题已隐藏",
            )),
          );
          if (theme.custom_label) {
            tools.append(makeTool("恢复命名", () => patchMemoryTheme(theme.topic, { label: "" }, "已恢复自动命名")));
          }
        }
        wrapper.appendChild(tools);
      }
      list.appendChild(wrapper);
    }
    if (hiddenThemes.length) {
      const toggle = document.createElement("button");
      toggle.type = "button";
      toggle.className = "memory-show-hidden";
      toggle.textContent = memoryShowHidden
        ? "收起已隐藏"
        : `显示已隐藏（${hiddenThemes.length}）`;
      toggle.addEventListener("click", () => {
        memoryShowHidden = !memoryShowHidden;
        renderMemoryThemes(memoryPayload);
      });
      list.appendChild(toggle);
    }
    els.memoryThemeList.replaceChildren(...list.children);
    if (els.memoryMeta) {
      const updated = Number(memoryPayload && memoryPayload.updated)
        ? new Date(Number(memoryPayload.updated) * 1000)
        : null;
      els.memoryMeta.textContent = updated
        ? `整理于 ${updated.toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" })}`
        : "每 30 分钟整理一次";
    }
  }

  async function patchMemoryTheme(topic, patch, successText) {
    if (memoryEditBusy) return;
    memoryEditBusy = true;
    try {
      const response = await fetch(`/api/memory/themes/${encodeURIComponent(topic)}`, {
        method: "PATCH",
        credentials: "same-origin",
        cache: "no-store",
        headers: { "Content-Type": "application/json" },
        body: JSON.stringify(patch),
      });
      let payload = null;
      try {
        payload = await response.json();
      } catch (err) {
        payload = null;
      }
      if (!response.ok) {
        throw new Error((payload && payload.error) || `HTTP ${response.status}`);
      }
      if (payload && Array.isArray(payload.themes)) renderMemoryThemes(payload);
      toast(successText);
    } catch (err) {
      toast(err.message || "主题调整失败", 3000);
    } finally {
      memoryEditBusy = false;
    }
  }

  function renameMemoryTheme(theme) {
    const next = window.prompt("给这个主题起个名字（留空恢复自动命名）", theme.label || "");
    if (next === null) return;
    const label = next.trim().slice(0, 24);
    patchMemoryTheme(theme.topic, { label }, label ? "主题已改名" : "已恢复自动命名");
  }

  function setMemoryManageMode(value) {
    memoryManageMode = Boolean(value);
    if (els.memoryManage) {
      els.memoryManage.textContent = memoryManageMode ? "完成" : "管理";
      els.memoryManage.classList.toggle("active", memoryManageMode);
      els.memoryManage.setAttribute("aria-pressed", String(memoryManageMode));
    }
    if (memoryPayload) renderMemoryThemes(memoryPayload);
  }

  function updateMemorySearchClear() {
    if (els.memoryDrawerSearchClear && els.memoryDrawerSearch) {
      els.memoryDrawerSearchClear.hidden = !els.memoryDrawerSearch.value;
    }
  }

  function updateMemorySortControl() {
    if (!els.memoryDrawerSort) return;
    els.memoryDrawerSort.hidden = !memoryDrawerQuery;
    for (const button of els.memoryDrawerSort.querySelectorAll("button[data-sort]")) {
      const active = button.dataset.sort === memoryDrawerSort;
      button.classList.toggle("active", active);
      button.setAttribute("aria-pressed", String(active));
    }
  }

  function updateMemoryRangeControl() {
    if (els.memoryDrawerRange) els.memoryDrawerRange.value = memoryDrawerRange;
  }

  function updateMemoryExportState() {
    if (!els.memoryDrawerExport) return;
    els.memoryDrawerExport.disabled = (
      memoryExportBusy || !memoryDrawerLoaded || !memoryDrawerTopic || memoryDrawerTotal <= 0
    );
    els.memoryDrawerExport.textContent = memoryExportBusy ? "导出中…" : "导出";
  }

  function renderMemoryEmotionChips(payload) {
    if (!els.memoryDrawerEmotions) return;
    const facets = Array.isArray(payload.emotions) ? payload.emotions.slice() : [];
    if (memoryDrawerEmotion && !facets.some((facet) => facet.name === memoryDrawerEmotion)) {
      facets.unshift({ name: memoryDrawerEmotion, count: 0 });
    }
    const total = Number(payload.query_total);
    const allCount = Number.isFinite(total) ? total : (Number(payload.all_total) || 0);
    const makeChip = (name, label, count) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = name === memoryDrawerEmotion ? "memory-emotion active" : "memory-emotion";
      button.setAttribute("aria-pressed", String(name === memoryDrawerEmotion));
      button.textContent = `${label} ${count}`;
      button.addEventListener("click", () => {
        if (memoryDrawerEmotion === name) return;
        memoryDrawerEmotion = name;
        reloadMemoryDrawer();
      });
      return button;
    };
    const chips = [makeChip("", "全部", allCount)];
    for (const facet of facets) {
      chips.push(makeChip(
        String(facet.name || ""),
        moodLabel(facet.name),
        Number(facet.count) || 0,
      ));
    }
    els.memoryDrawerEmotions.replaceChildren(...chips);
  }

  function renderMemoryThemeChips(payload) {
    if (!els.memoryDrawerThemes) return;
    if (memoryDrawerMode !== "global") {
      els.memoryDrawerThemes.hidden = true;
      els.memoryDrawerThemes.replaceChildren();
      return;
    }
    els.memoryDrawerThemes.hidden = false;
    const facets = Array.isArray(payload.themes) ? payload.themes.slice() : [];
    if (memoryDrawerTheme && !facets.some((facet) => facet.topic === memoryDrawerTheme)) {
      facets.unshift({
        topic: memoryDrawerTheme,
        label: payload.theme_label || memoryDrawerTheme,
        count: 0,
      });
    }
    const total = Number(payload.theme_total);
    const allCount = Number.isFinite(total) ? total : (Number(payload.query_total) || 0);
    const makeChip = (topic, label, count) => {
      const button = document.createElement("button");
      button.type = "button";
      button.className = topic === memoryDrawerTheme ? "memory-emotion active" : "memory-emotion";
      button.setAttribute("aria-pressed", String(topic === memoryDrawerTheme));
      button.textContent = `${label} ${count}`;
      button.addEventListener("click", () => {
        if (memoryDrawerTheme === topic) return;
        memoryDrawerTheme = topic;
        reloadMemoryDrawer();
      });
      return button;
    };
    const chips = [makeChip("", "全部主题", allCount)];
    for (const facet of facets) {
      chips.push(makeChip(
        String(facet.topic || ""),
        String(facet.label || facet.topic || ""),
        Number(facet.count) || 0,
      ));
    }
    els.memoryDrawerThemes.replaceChildren(...chips);
  }

  function renderMemoryEmpty(payload) {
    const box = document.createElement("div");
    box.className = "memory-empty";
    const isGlobal = memoryDrawerMode === "global";
    const title = document.createElement("b");
    title.textContent = payload.has_filters
      ? "没有匹配的记忆"
      : (isGlobal ? "还没有长期记忆" : "这条主题还没有记忆");
    const hint = document.createElement("small");
    hint.textContent = payload.has_filters
      ? "换个关键词，或直接清空筛选。"
      : (isGlobal
        ? "等长期记忆形成后，这里会汇总所有主题。"
        : "等她再经历一些事情，这里会慢慢长出来。");
    box.append(title, hint);
    if (payload.has_filters) {
      const reset = document.createElement("button");
      reset.type = "button";
      reset.className = "memory-empty-reset";
      reset.textContent = "清空筛选";
      reset.addEventListener("click", () => {
        memoryDrawerQuery = "";
        memoryDrawerEmotion = "";
        memoryDrawerTheme = "";
        memoryDrawerRange = "all";
        memoryDrawerSort = "time";
        if (els.memoryDrawerSearch) els.memoryDrawerSearch.value = "";
        updateMemorySearchClear();
        updateMemorySortControl();
        updateMemoryRangeControl();
        reloadMemoryDrawer();
      });
      box.appendChild(reset);
    }
    return box;
  }

  function reloadMemoryDrawer() {
    if (!memoryDrawerTopic || !els.memoryOverlay || els.memoryOverlay.hidden) return;
    if (memoryDrawerController) memoryDrawerController.abort();
    memoryDrawerRequestId += 1;
    memoryDrawerBusy = false;
    memoryDrawerController = new AbortController();
    memoryDrawerOffset = 0;
    loadMemoryDrawerPage(true);
  }

  function applyMemoryDrawerSearch() {
    clearTimeout(memoryDrawerSearchTimer);
    memoryDrawerSearchTimer = null;
    if (!els.memoryDrawerSearch) return;
    const next = els.memoryDrawerSearch.value.trim().slice(0, 80);
    updateMemorySearchClear();
    if (next === memoryDrawerQuery) return;
    memoryDrawerQuery = next;
    if (!memoryDrawerQuery) memoryDrawerSort = "time";
    updateMemorySortControl();
    reloadMemoryDrawer();
  }

  function scheduleMemoryDrawerSearch() {
    updateMemorySearchClear();
    clearTimeout(memoryDrawerSearchTimer);
    memoryDrawerSearchTimer = setTimeout(applyMemoryDrawerSearch, 260);
  }

  function closeMemoryDrawer() {
    if (memoryDrawerSearchTimer) {
      clearTimeout(memoryDrawerSearchTimer);
      memoryDrawerSearchTimer = null;
    }
    if (memoryDrawerController) {
      memoryDrawerController.abort();
      memoryDrawerController = null;
    }
    memoryDrawerRequestId += 1;
    memoryDrawerBusy = false;
    if (els.memoryOverlay) els.memoryOverlay.hidden = true;
  }

  function formatMemoryTime(timestamp) {
    const value = Number(timestamp);
    if (!Number.isFinite(value) || value <= 0) return "--";
    return new Date(value * 1000).toLocaleString("zh-CN", {
      month: "2-digit",
      day: "2-digit",
      hour: "2-digit",
      minute: "2-digit",
    });
  }

  function memoryDayKey(timestamp) {
    const value = Number(timestamp);
    if (!Number.isFinite(value) || value <= 0) return "";
    const date = new Date(value * 1000);
    return `${date.getFullYear()}-${String(date.getMonth() + 1).padStart(2, "0")}-${String(date.getDate()).padStart(2, "0")}`;
  }

  function memoryDayLabel(timestamp) {
    const value = Number(timestamp);
    if (!Number.isFinite(value) || value <= 0) return "";
    const date = new Date(value * 1000);
    const today = new Date();
    today.setHours(0, 0, 0, 0);
    const day = new Date(date);
    day.setHours(0, 0, 0, 0);
    const diff = Math.round((today.getTime() - day.getTime()) / 86400000);
    if (diff === 0) return "今天";
    if (diff === 1) return "昨天";
    if (date.getFullYear() === today.getFullYear()) {
      return `${date.getMonth() + 1} 月 ${date.getDate()} 日`;
    }
    return `${date.getFullYear()} 年 ${date.getMonth() + 1} 月 ${date.getDate()} 日`;
  }

  function appendMemoryDateDivider(timestamp) {
    if (!els.memoryDrawerList) return;
    const key = memoryDayKey(timestamp);
    const label = memoryDayLabel(timestamp);
    if (!key || !label || key === memoryDrawerLastDate) return;
    const divider = document.createElement("div");
    divider.className = "memory-date-divider";
    const text = document.createElement("span");
    text.textContent = label;
    divider.appendChild(text);
    els.memoryDrawerList.appendChild(divider);
    memoryDrawerLastDate = key;
  }

  function escapeRegExp(value) {
    return String(value).replace(/[.*+?^${}()|[\]\\]/g, "\\$&");
  }

  function highlightText(parent, text, query) {
    const raw = String(text || "");
    const terms = String(query || "").trim().split(/\s+/).filter(Boolean).slice(0, 8);
    if (!terms.length) {
      parent.textContent = raw;
      return;
    }
    const pattern = new RegExp(terms.map(escapeRegExp).join("|"), "gi");
    let cursor = 0;
    for (const match of raw.matchAll(pattern)) {
      if (!match[0]) continue;
      if (match.index > cursor) {
        parent.appendChild(document.createTextNode(raw.slice(cursor, match.index)));
      }
      const mark = document.createElement("mark");
      mark.textContent = match[0];
      parent.appendChild(mark);
      cursor = match.index + match[0].length;
    }
    if (cursor < raw.length) {
      parent.appendChild(document.createTextNode(raw.slice(cursor)));
    }
    if (!cursor && !parent.childNodes.length) parent.textContent = raw;
  }

  function renderMemoryRecord(memory) {
    const row = document.createElement("article");
    row.className = "memory-record";

    const head = document.createElement("div");
    head.className = "memory-record-head";
    const time = document.createElement("time");
    time.textContent = formatMemoryTime(memory.timestamp);
    if (Number(memory.timestamp) > 0) {
      time.title = new Date(Number(memory.timestamp) * 1000).toLocaleString("zh-CN");
    }
    const emotion = document.createElement("span");
    emotion.textContent = moodLabel(memory.emotion);
    const intensity = document.createElement("em");
    const value = Math.max(0, Math.min(1, Number(memory.intensity) || 0));
    intensity.textContent = `强度 ${value.toFixed(2)}`;
    head.append(time, emotion, intensity);

    const summary = document.createElement("p");
    const text = String(memory.summary || "").trim();
    const raw = String(memory.text || "").trim();
    highlightText(summary, text || raw || "（这条记忆没有留下文字）", memoryDrawerQuery);

    if (memory.theme_label) {
      const theme = document.createElement("button");
      theme.type = "button";
      theme.className = "memory-record-theme";
      theme.textContent = String(memory.theme_label);
      theme.title = `${memory.theme_label} · 只看这个主题`;
      theme.setAttribute("aria-label", `只看主题 ${memory.theme_label}`);
      theme.addEventListener("click", () => {
        if (memoryDrawerMode !== "global" || !memory.topic) return;
        if (memoryDrawerTheme === memory.topic) return;
        memoryDrawerTheme = memory.topic;
        reloadMemoryDrawer();
      });
      head.insertBefore(theme, emotion);
    }
    row.append(head, summary);
    if (raw && text && raw !== text) {
      const extra = document.createElement("small");
      highlightText(extra, raw, memoryDrawerQuery);
      row.appendChild(extra);
    }
    return row;
  }

  async function loadMemoryDrawerPage(reset = false) {
    if (memoryDrawerBusy || !memoryDrawerTopic) return;
    const requestId = memoryDrawerRequestId;
    const controller = memoryDrawerController;
    const offset = reset ? 0 : memoryDrawerOffset;
    memoryDrawerBusy = true;
    if (els.memoryDrawerMore) {
      els.memoryDrawerMore.disabled = true;
      els.memoryDrawerMore.textContent = "加载中…";
    }
    if (reset) {
      memoryDrawerOffset = 0;
      memoryDrawerTotal = 0;
      memoryDrawerLoaded = false;
      memoryDrawerLastDate = "";
      updateMemoryExportState();
      if (els.memoryDrawerList) els.memoryDrawerList.replaceChildren();
      if (els.memoryDrawerStatus) els.memoryDrawerStatus.textContent = "加载中…";
    }
    try {
      const params = new URLSearchParams({ limit: "20", offset: String(offset) });
      if (memoryDrawerQuery) params.set("q", memoryDrawerQuery);
      if (memoryDrawerEmotion) params.set("emotion", memoryDrawerEmotion);
      if (memoryDrawerTheme && memoryDrawerMode === "global") params.set("theme", memoryDrawerTheme);
      if (memoryDrawerRange !== "all") params.set("range", memoryDrawerRange);
      if (memoryDrawerSort === "relevance" && memoryDrawerQuery) params.set("sort", "relevance");
      const endpoint = memoryDrawerMode === "global"
        ? `/api/memory/search?${params.toString()}`
        : `/api/memory/themes/${encodeURIComponent(memoryDrawerTopic)}/memories?${params.toString()}`;
      const response = await fetch(
        endpoint,
        {
          credentials: "same-origin",
          cache: "no-store",
          signal: controller ? controller.signal : undefined,
        },
      );
      let payload = null;
      try {
        payload = await response.json();
      } catch (err) {
        payload = null;
      }
      if (!response.ok) {
        throw new Error((payload && payload.error) || `HTTP ${response.status}`);
      }
      if (requestId !== memoryDrawerRequestId || !payload || !Array.isArray(payload.items)) {
        return;
      }
      if (reset) els.memoryDrawerList.replaceChildren();
      if (reset && !payload.items.length) {
        els.memoryDrawerList.appendChild(renderMemoryEmpty(payload));
      }
      for (const item of payload.items) {
        appendMemoryDateDivider(item.timestamp);
        els.memoryDrawerList.appendChild(renderMemoryRecord(item));
      }
      memoryDrawerOffset = offset + payload.items.length;
      memoryDrawerTotal = Number(payload.total) || 0;
      memoryDrawerLoaded = true;
      updateMemoryExportState();
      const allTotal = Number(payload.all_total);
      const baseTotal = Number.isFinite(allTotal) ? allTotal : memoryDrawerTotal;
      const titleTotal = payload.has_filters
        ? `${memoryDrawerTotal} / ${baseTotal} 条记忆`
        : (memoryDrawerMode === "global"
          ? `${baseTotal} 条记忆`
          : `${baseTotal} 条主题记忆`);
      if (els.memoryDrawerTitle) {
        els.memoryDrawerTitle.textContent = payload.label || "主题记忆";
      }
      if (els.memoryDrawerSub) {
        els.memoryDrawerSub.textContent = `${titleTotal}${payload.hidden ? " · 已隐藏" : ""}`;
      }
      renderMemoryEmotionChips(payload);
      renderMemoryThemeChips(payload);
      memoryDrawerSort = payload.sort === "relevance" ? "relevance" : "time";
      updateMemorySortControl();
      if (els.memoryDrawerStatus) {
        const filteredNote = payload.has_filters ? " · 已筛选" : "";
        const sortNote = payload.sort === "relevance" ? " · 按相关度" : "";
        els.memoryDrawerStatus.textContent = `已显示 ${Math.min(memoryDrawerOffset, memoryDrawerTotal)} / ${memoryDrawerTotal}${sortNote}${filteredNote}`;
      }
      if (els.memoryDrawerMore) {
        els.memoryDrawerMore.hidden = !payload.has_more;
        els.memoryDrawerMore.textContent = "加载更多";
      }
    } catch (err) {
      if (err.name === "AbortError" || requestId !== memoryDrawerRequestId) return;
      if (reset) {
        memoryDrawerLoaded = false;
        updateMemoryExportState();
      }
      if (els.memoryDrawerStatus) els.memoryDrawerStatus.textContent = "加载失败，点击重试";
      if (els.memoryDrawerMore) {
        els.memoryDrawerMore.hidden = false;
        els.memoryDrawerMore.textContent = "重试";
      }
      toast(err.message || "主题记忆加载失败", 3000);
    } finally {
      if (requestId === memoryDrawerRequestId) {
        memoryDrawerBusy = false;
        if (els.memoryDrawerMore) els.memoryDrawerMore.disabled = false;
      }
    }
  }

  async function exportMemoryDrawer() {
    if (memoryExportBusy || !memoryDrawerTopic || !memoryDrawerLoaded) return;
    memoryExportBusy = true;
    updateMemoryExportState();
    try {
      const params = new URLSearchParams();
      if (memoryDrawerQuery) params.set("q", memoryDrawerQuery);
      if (memoryDrawerEmotion) params.set("emotion", memoryDrawerEmotion);
      if (memoryDrawerTheme && memoryDrawerMode === "global") params.set("theme", memoryDrawerTheme);
      if (memoryDrawerRange !== "all") params.set("range", memoryDrawerRange);
      if (memoryDrawerSort === "relevance" && memoryDrawerQuery) params.set("sort", "relevance");
      const endpoint = memoryDrawerMode === "global"
        ? `/api/memory/search/export?${params.toString()}`
        : `/api/memory/themes/${encodeURIComponent(memoryDrawerTopic)}/memories/export?${params.toString()}`;
      const response = await fetch(
        endpoint,
        { credentials: "same-origin", cache: "no-store" },
      );
      if (!response.ok) {
        let payload = null;
        try {
          payload = await response.json();
        } catch (err) {
          payload = null;
        }
        throw new Error((payload && payload.error) || `HTTP ${response.status}`);
      }
      const blob = await response.blob();
      const disposition = response.headers.get("Content-Disposition") || "";
      const match = disposition.match(/filename="([^"]+)"/i);
      const filename = match ? match[1] : `animat-memory-${memoryDrawerTopic}.md`;
      const url = URL.createObjectURL(blob);
      const link = document.createElement("a");
      link.href = url;
      link.download = filename;
      link.style.display = "none";
      document.body.appendChild(link);
      link.click();
      link.remove();
      setTimeout(() => URL.revokeObjectURL(url), 1500);
      toast(`已导出 ${memoryDrawerTotal} 条记忆`, 2500);
    } catch (err) {
      toast(err.message || "记忆导出失败", 3000);
    } finally {
      memoryExportBusy = false;
      updateMemoryExportState();
    }
  }

  function openMemoryDrawer(theme) {
    if (!els.memoryOverlay || !els.memoryDrawerList || !theme || !theme.topic) return;
    if (memoryDrawerSearchTimer) {
      clearTimeout(memoryDrawerSearchTimer);
      memoryDrawerSearchTimer = null;
    }
    if (memoryDrawerController) memoryDrawerController.abort();
    memoryDrawerRequestId += 1;
    memoryDrawerBusy = false;
    memoryDrawerController = new AbortController();
    memoryDrawerMode = "theme";
    memoryDrawerTopic = theme.topic;
    memoryDrawerOffset = 0;
    memoryDrawerTotal = Number(theme.count) || 0;
    memoryDrawerQuery = "";
    memoryDrawerEmotion = "";
    memoryDrawerTheme = "";
    memoryDrawerRange = "all";
    memoryDrawerSort = "time";
    memoryDrawerLoaded = false;
    if (els.memoryDrawerSearch) els.memoryDrawerSearch.value = "";
    updateMemorySearchClear();
    updateMemorySortControl();
    updateMemoryRangeControl();
    updateMemoryExportState();
    if (els.memoryDrawerEmotions) els.memoryDrawerEmotions.replaceChildren();
    if (els.memoryDrawerThemes) {
      els.memoryDrawerThemes.hidden = true;
      els.memoryDrawerThemes.replaceChildren();
    }
    els.memoryOverlay.hidden = false;
    els.memoryDrawerList.replaceChildren();
    if (els.memoryDrawerTitle) els.memoryDrawerTitle.textContent = theme.label || "主题记忆";
    if (els.memoryDrawerSub) {
      els.memoryDrawerSub.textContent = `${memoryDrawerTotal} 条主题记忆${theme.hidden ? " · 已隐藏" : ""}`;
    }
    if (els.memoryDrawerStatus) els.memoryDrawerStatus.textContent = "加载中…";
    if (els.memoryDrawerMore) {
      els.memoryDrawerMore.hidden = true;
      els.memoryDrawerMore.textContent = "加载更多";
    }
    if (els.memoryDrawerClose) els.memoryDrawerClose.focus();
    loadMemoryDrawerPage(true);
  }

  function openGlobalMemoryDrawer() {
    if (!els.memoryOverlay || !els.memoryDrawerList) return;
    if (memoryDrawerSearchTimer) {
      clearTimeout(memoryDrawerSearchTimer);
      memoryDrawerSearchTimer = null;
    }
    if (memoryDrawerController) memoryDrawerController.abort();
    memoryDrawerRequestId += 1;
    memoryDrawerBusy = false;
    memoryDrawerController = new AbortController();
    memoryDrawerMode = "global";
    memoryDrawerTopic = "all";
    memoryDrawerOffset = 0;
    memoryDrawerTotal = 0;
    memoryDrawerQuery = "";
    memoryDrawerEmotion = "";
    memoryDrawerTheme = "";
    memoryDrawerRange = "all";
    memoryDrawerSort = "time";
    memoryDrawerLoaded = false;
    if (els.memoryDrawerSearch) els.memoryDrawerSearch.value = "";
    updateMemorySearchClear();
    updateMemorySortControl();
    updateMemoryRangeControl();
    updateMemoryExportState();
    if (els.memoryDrawerEmotions) els.memoryDrawerEmotions.replaceChildren();
    if (els.memoryDrawerThemes) {
      els.memoryDrawerThemes.hidden = false;
      els.memoryDrawerThemes.replaceChildren();
    }
    els.memoryOverlay.hidden = false;
    els.memoryDrawerList.replaceChildren();
    if (els.memoryDrawerTitle) els.memoryDrawerTitle.textContent = "全部记忆";
    if (els.memoryDrawerSub) els.memoryDrawerSub.textContent = "跨主题搜索";
    if (els.memoryDrawerStatus) els.memoryDrawerStatus.textContent = "加载中…";
    if (els.memoryDrawerMore) {
      els.memoryDrawerMore.hidden = true;
      els.memoryDrawerMore.textContent = "加载更多";
    }
    if (els.memoryDrawerClose) els.memoryDrawerClose.focus();
    loadMemoryDrawerPage(true);
  }

  async function undoMemoryTheme() {
    const button = els.memoryUndo;
    if (!button || button.disabled || memoryEditBusy) return;
    memoryEditBusy = true;
    button.disabled = true;
    const original = button.textContent || "撤销";
    button.textContent = "撤销中";
    try {
      const response = await fetch("/api/memory/themes/undo", {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
      });
      let payload = null;
      try {
        payload = await response.json();
      } catch (err) {
        payload = null;
      }
      if (!response.ok) {
        throw new Error((payload && payload.error) || `HTTP ${response.status}`);
      }
      if (payload && Array.isArray(payload.themes)) renderMemoryThemes(payload);
      toast("已撤销上一步主题调整");
    } catch (err) {
      toast(err.message || "撤销失败", 3000);
    } finally {
      memoryEditBusy = false;
      button.textContent = original;
      if (memoryPayload && memoryPayload.can_undo) button.disabled = false;
    }
  }

  async function refreshMemoryThemes() {
    const button = els.memoryRefresh;
    if (!button || button.disabled) return;
    const original = button.textContent || "整理";
    button.disabled = true;
    button.classList.add("busy");
    button.textContent = "整理中";
    try {
      const response = await fetch("/api/memory/themes/refresh", {
        method: "POST",
        credentials: "same-origin",
        cache: "no-store",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      renderMemoryThemes(await response.json());
      toast("长期记忆已重新整理");
    } catch (err) {
      toast("整理失败，稍后再试", 3000);
    } finally {
      button.disabled = false;
      button.classList.remove("busy");
      button.textContent = original;
    }
  }

  async function loadMemoryThemes() {
    if (!els.memoryThemes) return;
    try {
      const response = await fetch("/api/memory/themes", {
        credentials: "same-origin",
        cache: "no-store",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      renderMemoryThemes(await response.json());
    } catch (err) {
      // 记忆面板是增强信息，失败时安静隐藏，不影响主对话。
      els.memoryThemes.hidden = true;
    }
  }

  function dreamAgo(ts) {
    const stamp = Number(ts) || 0;
    if (!stamp) return "";
    const seconds = Math.max(0, Date.now() / 1000 - (stamp > 1e12 ? stamp / 1000 : stamp));
    if (seconds < 60) return "刚刚";
    if (seconds < 3600) return `${Math.floor(seconds / 60)} 分钟前`;
    if (seconds < 86400) return `${Math.floor(seconds / 3600)} 小时前`;
    return new Date(stamp > 1e12 ? stamp : stamp * 1000)
      .toLocaleTimeString("zh-CN", { hour: "2-digit", minute: "2-digit" });
  }

  async function loadDreamLog() {
    if (!els.memoryDream) return;
    try {
      const response = await fetch("/api/memory/dreams?limit=1", {
        credentials: "same-origin",
        cache: "no-store",
      });
      if (!response.ok) throw new Error(`HTTP ${response.status}`);
      const payload = await response.json();
      const dream = Array.isArray(payload.dreams) ? payload.dreams[0] : null;
      if (!dream) {
        els.memoryDream.hidden = true;
        return;
      }
      const memories = Array.isArray(dream.memories) ? dream.memories : [];
      const fragments = [];
      memories.forEach((memory) => {
        const raw = prettyMemoryText(memory && (memory.summary || memory.text) || "", 2);
        if (!raw) return;
        const pieces = raw.match(/[^。！？!?；;\n]+[。！？!?]?/g) || [raw];
        pieces.forEach((piece) => fragments.push(piece));
      });
      const parts = dedupeSentenceParts(fragments, 3);
      if (els.memoryDreamMeta) {
        els.memoryDreamMeta.textContent =
          `${dreamAgo(dream.created_at)} · ${memories.length} 段旧记忆重新浮现`;
      }
      if (els.memoryDreamText) {
        els.memoryDreamText.textContent = parts.length
          ? joinMemorySentences(parts) + (memories.length > parts.length ? "…" : "")
          : "几段没有留下文字的旧经历";
      }
      els.memoryDream.hidden = false;
    } catch (err) {
      // 梦境日志是氛围信息，读取失败就当作还没有梦。
      els.memoryDream.hidden = true;
    }
  }

  function showAvatarFallback() {
    if (!els.avatarFallback || document.body.dataset.avatar === "ready") return;
    els.avatarFallback.hidden = false;
    const loading = document.getElementById("avatarLoading");
    if (loading) loading.classList.add("hide");
  }

  /* ── 电脑操作：它想动手，先问你 ── */
  let pcPendingId = null;
  let pcCountdown = 0;
  let pcTick = 0;

  function hidePcAsk() {
    pcPendingId = null;
    clearInterval(pcTick);
    if (els.pcAsk) {
      els.pcAsk.hidden = true;
      els.pcAsk.classList.remove("show");
    }
  }

  let pcBusyTimer = 0;
  let pcBusyTaskId = "";
  function setPcBusy(text, busy, id = "", abortable = false) {
    if (!els.pcBusy) return;
    clearTimeout(pcBusyTimer);
    pcBusyTaskId = busy ? String(id || "") : "";
    if (els.pcStop) els.pcStop.hidden = !(busy && abortable && pcBusyTaskId);
    if (!busy) {
      els.pcBusy.hidden = true;
      return;
    }
    if (els.pcBusyText) els.pcBusyText.textContent = String(text || "正在操作…");
    els.pcBusy.title = String(text || "正在操作电脑");
    els.pcBusy.setAttribute("aria-label", els.pcBusy.title);
    els.pcBusy.hidden = false;
    // 兜底：万一后端没发“收工”，两分半后自己收起来，别一直挂着
    pcBusyTimer = setTimeout(() => setPcBusy("", false), 240000);
  }

  function showPcAsk(d) {
    if (!els.pcAsk) return;
    pcPendingId = String(d.id || "");
    pcCountdown = Math.max(3, Number(d.expires) || 20);
    const detail = String(d.detail || "").trim();
    const seconds = Math.max(60, Number(d.grant_seconds) || 300);
    if (els.pcAskAllowTask) {
      const minutes = Math.round(seconds / 60);
      els.pcAskAllowTask.hidden = !d.scopeable;
      els.pcAskAllowTask.textContent = minutes >= 1 ? `这个软件 ${minutes} 分钟内都允许` : "这个软件先别问了";
    }
    const paint = () => {
      els.pcAskDetail.textContent =
        (detail ? detail + " · " : "") + pcCountdown + " 秒内不回复就当没这回事";
    };
    els.pcAskTitle.textContent = d.title || "要我动手吗";
    paint();
    els.pcAsk.hidden = false;
    els.pcAsk.classList.add("show");
    clearInterval(pcTick);
    pcTick = setInterval(() => {
      pcCountdown -= 1;
      if (pcCountdown <= 0) {
        hidePcAsk();
        toast("等太久，这次就算了");
        return;
      }
      paint();
    }, 1000);
  }

  function answerPcAsk(allow, scope) {
    if (!pcPendingId) return;
    const id = pcPendingId;
    hidePcAsk();
    if (!wsReady()) {
      toast("还没连上，这次没送到");
      return;
    }
    const payload = { type: "pc_decision", id, allow: Boolean(allow) };
    if (scope) payload.scope = scope;
    ws.send(JSON.stringify(payload));
    if (!allow) toast("那我先不动");
    else if (scope === "task") toast("好，这个软件接下来几分钟我直接动手");
    else toast("好，我去做");
  }

  if (els.pcAskAllow) els.pcAskAllow.addEventListener("click", () => answerPcAsk(true, "once"));
  if (els.pcAskAllowTask)
    els.pcAskAllowTask.addEventListener("click", () => answerPcAsk(true, "task"));
  if (els.pcAskDeny) els.pcAskDeny.addEventListener("click", () => answerPcAsk(false, "once"));
  if (els.pcStop) {
    els.pcStop.addEventListener("click", (event) => {
      event.preventDefault();
      event.stopPropagation();
      if (!pcBusyTaskId) return;
      if (!wsReady()) {
        toast("还没连上，没停下");
        return;
      }
      ws.send(JSON.stringify({ type: "pc_abort", id: pcBusyTaskId }));
      setPcBusy("", false);
      toast("叫她停下了");
    });
  }

  if (els.avatarRetry) {
    els.avatarRetry.addEventListener("click", () => {
      const url = new URL(location.href);
      url.searchParams.set("retry", String(Date.now()));
      location.replace(url.toString());
    });
  }

  const avatarObserver = new MutationObserver(() => {
    if (document.body.dataset.avatar === "ready") {
      if (els.avatarFallback) els.avatarFallback.hidden = true;
    } else if (document.body.dataset.avatar === "error") {
      showAvatarFallback();
    }
  });
  avatarObserver.observe(document.body, { attributes: true, attributeFilter: ["data-avatar"] });
  window.setTimeout(showAvatarFallback, 18000);

  /* ── 身体 ── */
  function paintBody(d) {
    const battery = clamp(num(d.battery_pct), 0, 100);
    const temp = num(d.temperature);
    const tilt = num(d.imu_tilt_deg);
    const charging = Boolean(d.charging);

    els.batteryRing.style.setProperty("--pct", battery.toFixed(1));
    els.batteryRing.classList.toggle("low", battery < 20);
    els.batteryRing.classList.toggle("charging", charging);
    els.batteryVal.textContent = battery.toFixed(0);
    els.chargeTag.textContent = charging ? "充电中" : "电量";

    els.tempVal.textContent = temp ? temp.toFixed(1) : "--";
    els.tiltVal.textContent = Number.isFinite(tilt) ? tilt.toFixed(1) : "--";
    els.modeVal.textContent = charging ? "充电中" : battery < 20 ? "低电" : "运行";

    if (els.autonomyDetail) {
      els.autonomyDetail.textContent = `电量 ${battery.toFixed(0)}% · 体温 ${Number.isFinite(temp) ? temp.toFixed(1) + "°C" : "--"} · ${charging ? "充电中" : "运行"}`;
    }
  }

  function onBody(d) {
    liveState.body = d;
    if (!telemetryFrozen) paintBody(d);
  }

  function paintVitals(d) {
    for (const [key] of VITALS) {
      const item = vitalEls[key];
      if (!item || d[key] === undefined) continue;
      const value = clamp(num(d[key]), 0, 100);
      item.fill.style.width = `${value}%`;
      item.value.textContent = value.toFixed(0);
      item.row.classList.toggle("low", value < 25);
    }
    paintVitalsStory();
  }

  function paintVitalsStory() {
    if (!els.vitalsStory) return;
    const v = liveState.vitals;
    if (!v) {
      els.vitalsStory.textContent = "正在感知内在状态…";
      return;
    }
    const get = (key) => clamp(num(v[key], 100), 0, 100);
    const viability = get("viability");
    const integrity = get("integrity");
    const affiliation = get("affiliation");
    const competence = get("competence");
    const exploration = get("exploration");
    let line;
    if (viability < 25) {
      line = "能量偏低，动作会慢一点";
    } else if (integrity < 25) {
      line = "内部有点不稳，正在收紧自己";
    } else if (affiliation < 25 && exploration < 25) {
      line = "安静得有点空，想有人在身边";
    } else if (affiliation < 25) {
      line = "整体稳定，但有点孤单";
    } else if (exploration < 25) {
      line = "有点闷，暂时不想动";
    } else if (competence < 25) {
      line = "有点没底，正在确认自己";
    } else if (exploration > 78) {
      line = "状态平稳，想找点新东西";
    } else {
      line = "状态平稳，呼吸均匀";
    }
    // 情绪已经在上面的徽章/天气里说过了，这里不重复，只留一句状态描述
    els.vitalsStory.textContent = line;
  }

  function onVitals(d) {
    liveState.vitals = { ...d };
    if (!telemetryFrozen) paintVitals(d);
  }

  function onEmotion(d) {
    liveState.emotion = d;
    const mood = moodOf(d);
    if (mood) setMood(mood);
    paintVitalsStory();
  }

  /* ── 意识流滚动：只在贴近底部时自动跟随，否则给一个“回到最新” ── */
  function isNearBottom() {
    if (!els.thoughts) return true;
    return els.thoughts.scrollHeight - els.thoughts.scrollTop - els.thoughts.clientHeight < 140;
  }

  let cutTopEl = null;

  function markCutTop() {
    if (!els.thoughts) return;
    if (cutTopEl) {
      cutTopEl.classList.remove("cut");
      cutTopEl = null;
    }
    const top = els.thoughts.getBoundingClientRect().top;
    for (const el of els.thoughts.children) {
      if (!el.classList || !el.classList.contains("thought")) continue;
      const r = el.getBoundingClientRect();
      if (r.bottom <= top + 2) continue;
      if (r.top < top - 2) {
        el.classList.add("cut");
        cutTopEl = el;
      }
      break;
    }
  }

  function updateJump() {
    if (!els.streamJump || !els.thoughts) return;
    markCutTop();
    const distance = els.thoughts.scrollHeight - els.thoughts.scrollTop - els.thoughts.clientHeight;
    const show = distance > 120 && els.thoughts.children.length > 1;
    els.streamJump.hidden = !show;
  }

  function scrollToLatest(behavior = "auto") {
    if (!els.thoughts) return;
    els.thoughts.scrollTo({ top: els.thoughts.scrollHeight, behavior });
    if (behavior === "auto") updateJump();
  }

  /* ── 意识流 ── */
  function pushThought({ tag, text, cls, mood, time, silent = false }) {
    const body = cleanText(text);
    if (!body) return;
    const empty = els.thoughts.querySelector(".empty");
    if (empty) empty.remove();

    const item = document.createElement("div");
    item.className = `thought ${cls || ""}`.trim();

    const meta = document.createElement("div");
    meta.className = "meta";
    const timeEl = document.createElement("span");
    // 历史补发时要还原它原本发生的时间，不能全显示成"现在"
    let stamp = Number(time);
    if (Number.isFinite(stamp) && stamp > 0) {
      if (stamp < 1e12) stamp *= 1000;
    } else {
      stamp = Date.now();
    }
    const when = new Date(stamp);
    timeEl.textContent = Number.isNaN(when.getTime())
      ? new Date().toLocaleTimeString("zh-CN", { hour12: false })
      : when.toLocaleTimeString("zh-CN", { hour12: false });
    const tagEl = document.createElement("span");
    tagEl.className = "tag";
    tagEl.textContent = tag;
    meta.append(timeEl, tagEl);

    if (mood && MOODS[mood]) {
      const moodEl = document.createElement("span");
      moodEl.textContent = MOODS[mood][0];
      meta.appendChild(moodEl);
    }

    const textEl = document.createElement("div");
    textEl.className = "text";
    textEl.textContent = body;

    item.append(meta, textEl);
    const isUser = String(cls || "").includes("user");
    // 电脑操作是"发生了一件事"，不是她新说了一句话：不抢“最新一句”的标记
    const isPcNote = String(cls || "").split(/\s+/).includes("pc");
    if (!isUser && !isPcNote) {
      els.thoughts.querySelectorAll(".thought.latest").forEach((el) => el.classList.remove("latest"));
      item.classList.add("latest");
    }
    els.thoughts.appendChild(item);
    thoughtCount += 1;
    if (els.thoughtCount) els.thoughtCount.textContent = String(thoughtCount);

    while (els.thoughts.children.length > 80) {
      els.thoughts.firstElementChild.remove();
    }

    if (silent) {
      updateJump();
    } else if (isNearBottom()) {
      scrollToLatest();
    } else {
      updateJump();
    }
    return item;
  }

  function onThought(d, snapshot = false) {
    const key = `t|${d.timestamp || 0}|${String(d.text || "").slice(0, 80)}`;
    if (seenTimeline.has(key)) return;
    rememberTimeline(key);
    const body = cleanText(d.text);
    let stamp = Number(d.timestamp);
    if (Number.isFinite(stamp) && stamp > 0) {
      if (stamp < 1e12) stamp *= 1000;
    } else {
      stamp = Date.now();
    }
    // 模型偶尔会卡在同一句里反复自言自语；同样的主动念头 30 秒内只画一次
    if (d.utterance_type !== "response" && body) {
      if (body === lastProactiveText && stamp - lastProactiveStamp < 90000) return;
      lastProactiveText = body;
      lastProactiveStamp = stamp;
    }
    if (d.utterance_type !== "response" && body) {
      if (!snapshot || !innerState.text || stamp >= innerState.ts) {
        innerState.text = body;
        innerState.ts = stamp;
        innerState.kind = "thought";
      }
    }
    liveState.thought = d;
    liveState.lastThoughtAt = performance.now();
    renderInnerCard();
    if (d.utterance_type === "response") resetNextHint();
    const tag =
      d.utterance_type === "response" ? "回应" : d.trigger === "external" ? "外界" : "自发";
    pushThought({
      tag,
      text: d.text,
      cls: d.utterance_type === "response" ? "speak" : "",
      mood: String(d.emotion || "").toUpperCase(),
      time: d.timestamp,
    });
    // 回应型念头先到的时候，右栏就能看到她的回答；随后 speech 事件负责朗读与高亮
    if (d.utterance_type === "response" && body && !snapshot) {
      setDialogueHer(body, stamp, { response: true });
    }
  }

  /* ── 语音输出：本地 Edge TTS，失败回退浏览器 ── */
  const synth = window.speechSynthesis || null;
  let browserVoices = [];
  let ttsEnabled = localStorage.getItem("animat.tts") !== "0";
  let voiceId = localStorage.getItem("animat.voice") || "zh-CN-XiaoyiNeural";
  let currentAudio = null;
  let ttsFailures = 0;
  // 连续对话：只有"这一轮是语音说的"才会在她说完后自动开麦；
  // 打字不会把麦克风偷偷打开。
  let continuousMode = localStorage.getItem("animat.continuous") === "1";
  let awaitVoiceReply = false;
  let continuousTimer = 0;
  // 连续对话时，她朗读期间只开一个轻量麦克风监听：用户直接开口就打断。
  // 监听只在“她正在说”的窗口内存在，播完立刻释放，不常驻占用麦克风。
  let bargeStream = null;
  let bargeCtx = null;
  let bargeTimer = 0;
  let bargeArmTimer = 0;
  let bargeHits = 0;
  let bargeStarting = false;
  const BARGE_RMS = 0.07;
  const BARGE_HITS = 5;

  function refreshBrowserVoices() {
    if (!synth) return;
    const all = synth.getVoices();
    const zh = all.filter((v) => /^zh/i.test(v.lang) || /Chinese|中文|普通话/i.test(v.name));
    browserVoices = zh.length ? zh : all;
  }

  if (synth) {
    refreshBrowserVoices();
    if (typeof synth.addEventListener === "function") {
      synth.addEventListener("voiceschanged", refreshBrowserVoices);
    }
    synth.onvoiceschanged = refreshBrowserVoices;
  }

  async function loadVoiceCatalog() {
    try {
      const res = await fetch("/api/voices");
      if (!res.ok) throw new Error(String(res.status));
      const data = await res.json();
      els.voiceSelect.innerHTML = "";
      for (const v of data.voices || []) {
        const opt = document.createElement("option");
        opt.value = v.id;
        opt.textContent = v.name;
        els.voiceSelect.appendChild(opt);
      }
      const saved = localStorage.getItem("animat.voice");
      const hasSaved = [...els.voiceSelect.options].some((o) => o.value === saved);
      // 这次把默认声音换成甜美音色；旧缓存里的晓晓只迁移一次，
      // 之后用户自己选的音色继续保留。
      const VOICE_PREF_VERSION = "sweet-1";
      const prefVersion = localStorage.getItem("animat.voiceVer");
      const forceDefault = !saved || prefVersion !== VOICE_PREF_VERSION;
      els.voiceSelect.value = forceDefault
        ? data.default || "zh-CN-XiaoyiNeural"
        : hasSaved
          ? saved
          : data.default || "zh-CN-XiaoyiNeural";
      voiceId = els.voiceSelect.value;
      localStorage.setItem("animat.voice", voiceId);
      localStorage.setItem("animat.voiceVer", VOICE_PREF_VERSION);
    } catch (err) {
      els.voiceSelect.innerHTML = '<option value="zh-CN-XiaoyiNeural">晓伊 · 甜美活泼女声</option>';
      voiceId = els.voiceSelect.value;
    }
  }

  function stopBargeMonitor() {
    clearInterval(bargeTimer);
    clearTimeout(bargeArmTimer);
    bargeTimer = 0;
    bargeArmTimer = 0;
    bargeHits = 0;
    if (bargeCtx) {
      bargeCtx.close().catch(() => {});
      bargeCtx = null;
    }
    if (bargeStream) {
      bargeStream.getTracks().forEach((track) => track.stop());
      bargeStream = null;
    }
  }

  function armBargeMonitor() {
    if (!continuousMode || !ttsEnabled || document.hidden) return;
    stopBargeMonitor();
    // 等 450ms 再开麦：让回声消除先适应正在播放的扬声器声音，
    // 否则第一帧很容易把她自己的声音当成用户。
    bargeArmTimer = setTimeout(() => {
      bargeArmTimer = 0;
      if (document.body.classList.contains("speaking")) startBargeMonitor();
    }, 450);
  }

  async function startBargeMonitor() {
    if (bargeStarting || bargeStream) return;
    if (!continuousMode || recording || browserListening || document.hidden) return;
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) return;
    if (!currentAudio && !(synth && synth.speaking) && !document.body.classList.contains("speaking")) {
      return;
    }
    bargeStarting = true;
    try {
      const stream = await navigator.mediaDevices.getUserMedia({
        audio: {
          channelCount: 1,
          echoCancellation: true,
          noiseSuppression: true,
          autoGainControl: true,
        },
      });
      if (!continuousMode || document.hidden) {
        stream.getTracks().forEach((track) => track.stop());
        return;
      }
      bargeStream = stream;
      const AudioCtx = window.AudioContext || window.webkitAudioContext;
      bargeCtx = new AudioCtx();
      if (bargeCtx.state === "suspended") await bargeCtx.resume();
      const source = bargeCtx.createMediaStreamSource(stream);
      const analyser = bargeCtx.createAnalyser();
      analyser.fftSize = 1024;
      analyser.smoothingTimeConstant = 0.35;
      source.connect(analyser);
      const buf = new Float32Array(analyser.fftSize);
      bargeHits = 0;
      bargeTimer = setInterval(() => {
        if (!bargeStream || !bargeCtx) return;
        const stillSpeaking =
          document.body.classList.contains("speaking") ||
          (currentAudio && !currentAudio.paused) ||
          (synth && synth.speaking);
        if (!stillSpeaking) {
          stopBargeMonitor();
          return;
        }
        analyser.getFloatTimeDomainData(buf);
        let sum = 0;
        for (let i = 0; i < buf.length; i += 1) sum += buf[i] * buf[i];
        const rms = Math.sqrt(sum / buf.length);
        // 连续 5 帧（约 400ms）超过阈值才算“用户开口”，
        // 避免咳嗽、键盘声、她自己的尾音触发。
        if (rms >= BARGE_RMS) bargeHits += 1;
        else bargeHits = Math.max(0, bargeHits - 1);
        if (bargeHits >= BARGE_HITS) {
          stopSpeaking();
          toast("听到了，你说。", 2400);
          setTimeout(() => {
            if (recording || browserListening || document.hidden) return;
            startRecording().catch(() => toast("听到了，但麦克风没打开", 4000));
          }, 220);
        }
      }, 80);
    } catch (err) {
      stopBargeMonitor();
    } finally {
      bargeStarting = false;
    }
  }

  function stopSpeaking() {
    stopBargeMonitor();
    if (currentAudio) {
      try {
        currentAudio.pause();
        currentAudio.src = "";
      } catch (err) {
        /* ignore */
      }
      currentAudio = null;
    }
    if (synth) synth.cancel();
    els.speechText.classList.remove("speaking");
    document.body.classList.remove("speaking");
  }

  function browserSpeak(text, rate, volume, continueAfter = false) {
    if (!synth) return;
    const utter = new SpeechSynthesisUtterance(text);
    utter.lang = "zh-CN";
    utter.rate = clamp(num(rate, 1), 0.6, 1.8);
    utter.volume = clamp(num(volume, 0.8), 0.1, 1);
    const voice =
      browserVoices.find((v) => /^zh[-_]CN/i.test(v.lang)) ||
      browserVoices.find((v) => /^zh/i.test(v.lang)) ||
      browserVoices[0];
    if (voice) utter.voice = voice;
    utter.onstart = () => {
      els.speechText.classList.add("speaking");
      document.body.classList.add("speaking");
      armBargeMonitor();
    };
    utter.onend = () => {
      stopBargeMonitor();
      els.speechText.classList.remove("speaking");
      document.body.classList.remove("speaking");
      if (continueAfter) maybeContinueListening();
    };
    utter.onerror = () => {
      stopBargeMonitor();
      els.speechText.classList.remove("speaking");
      document.body.classList.remove("speaking");
      if (continueAfter) maybeContinueListening(1500);
    };
    synth.speak(utter);
  }

  async function speak(text, rate, volume, force = false, continueAfter = false) {
    if (!ttsEnabled && !force) return;
    const body = cleanText(text);
    if (!body) return;
    stopSpeaking();
    const vol = clamp(num(volume, 0.8), 0.1, 1);
    const speed = clamp(num(rate, 1), 0.6, 1.8);
    if (ttsFailures >= 3) {
      browserSpeak(body, speed, vol, continueAfter);
      return;
    }
    const url =
      `/api/tts?text=${encodeURIComponent(body)}` +
      `&voice=${encodeURIComponent(voiceId)}` +
      `&rate=${speed.toFixed(2)}&volume=${vol.toFixed(2)}`;
    try {
      const audio = new Audio(url);
      audio.preload = "auto";
      audio.volume = 1;
      currentAudio = audio;
      audio.onplaying = () => {
        els.speechText.classList.add("speaking");
        document.body.classList.add("speaking");
        armBargeMonitor();
      };
      audio.onended = () => {
        stopBargeMonitor();
        const wasActive = currentAudio === audio;
        els.speechText.classList.remove("speaking");
        document.body.classList.remove("speaking");
        if (wasActive) currentAudio = null;
        if (wasActive && continueAfter) maybeContinueListening();
      };
      audio.onerror = () => {
        stopBargeMonitor();
        const wasActive = currentAudio === audio;
        els.speechText.classList.remove("speaking");
        document.body.classList.remove("speaking");
        if (wasActive) currentAudio = null;
        if (wasActive && continueAfter) maybeContinueListening(1500);
      };
      await audio.play();
    } catch (err) {
      ttsFailures += 1;
      if (currentAudio) currentAudio = null;
      browserSpeak(body, speed, vol, continueAfter);
    }
  }

  function clearContinuousWait() {
    clearTimeout(continuousTimer);
    continuousTimer = 0;
    awaitVoiceReply = false;
  }

  function startContinuousRecording() {
    if (!continuousMode || recording || browserListening) return;
    startRecording().catch((err) => {
      setContinuousMode(false, { autoStart: false, announce: false });
      const denied =
        err &&
        (err.name === "NotAllowedError" ||
          err.name === "PermissionDeniedError" ||
          err.name === "SecurityError");
      toast(
        denied
          ? "麦克风被浏览器拦住了：允许后再打开连续对话"
          : "麦克风打不开，连续对话先关掉",
        7000,
      );
    });
  }

  function setContinuousMode(next, { autoStart = true, announce = true } = {}) {
    continuousMode = Boolean(next);
    localStorage.setItem("animat.continuous", continuousMode ? "1" : "0");
    if (els.continuousToggle) els.continuousToggle.checked = continuousMode;
    document.body.classList.toggle("continuous-on", continuousMode);
    clearContinuousWait();
    if (!continuousMode) {
      stopBargeMonitor();
      if (announce) toast("连续对话已关：这一轮说完就停");
      return;
    }
    if (announce) toast("连续对话已开：她说完会自动接着听；她说话时你直接开口也能打断");
    if (!autoStart || recording || browserListening || document.hidden) return;
    if (els.mic.classList.contains("transcribing")) return;
    // 用户刚主动打开，就先开麦；之后由回复结束的时点接力
    stopSpeaking();
    continuousTimer = setTimeout(() => {
      continuousTimer = 0;
      if (!continuousMode || recording || browserListening) return;
      startContinuousRecording();
    }, 260);
  }

  function maybeContinueListening(delay = 900) {
    if (!continuousMode || !awaitVoiceReply) return;
    if (recording || browserListening || els.mic.classList.contains("transcribing")) return;
    if (document.hidden) return;
    // 用户在打字、或输入框里已经有草稿，就别把麦克风抢回来
    if (document.activeElement === els.sayInput || els.sayInput.value.trim()) return;
    clearTimeout(continuousTimer);
    continuousTimer = setTimeout(() => {
      continuousTimer = 0;
      if (!continuousMode || !awaitVoiceReply) return;
      if (recording || browserListening || document.hidden) return;
      if (document.activeElement === els.sayInput || els.sayInput.value.trim()) return;
      awaitVoiceReply = false;
      toast("接着说，我在听…", 2200);
      startContinuousRecording();
    }, delay);
  }

  function onSpeech(d, snapshot = false) {
    const p = d.params || d;
    liveState.speech = p;
    liveState.lastSpeechAt = performance.now();
    const text = cleanText(p.text);
    if (!text) return;
    const isMutter = p.mode === "mutter";
    const baseVol = num(p.volume, 0.8);
    // 对话回复至少给到 0.7：焦虑/低落情绪会把音量压到 0.5，听起来像没电
    const volume = isMutter ? baseVol * 0.55 : Math.max(baseVol, 0.7);
    // 对话语速别低于 0.9：0.8 听起来拖沓，自言自语保留情绪化的慢速
    const speed = isMutter ? p.rate : Math.max(num(p.rate, 1), 0.9);
    // 这句是不是"回应你说的话"：只有回应结束才接力开麦，自言自语不接力
    const speechType = String(p.utterance_type || "").toLowerCase();
    const lastThought = liveState.thought;
    const isResponse = speechType
      ? speechType === "response"
      : Boolean(lastThought && lastThought.utterance_type === "response") &&
        performance.now() - num(liveState.lastThoughtAt) < 15000;
    // 右栏只保留“我和她的对话”：自言自语/小声嘀咕绝不覆盖当前对话，只进心声卡展示
    if (isResponse) {
      setDialogueHer(text, Date.now() / 1000, { response: true });
    } else if (!snapshot) {
      innerState.text = text;
      innerState.ts = Date.now();
      innerState.kind = "murmur";
      renderInnerCard();
    }
    if (snapshot) return;
    const speakText = speechExcerpt(text, isMutter ? 80 : 115);
    speak(speakText, speed, volume, false, isResponse);
    if (isResponse && !ttsEnabled) maybeContinueListening(1200);
  }

  /* ── 语音输入：浏览器录音成 WAV，交给本地 SenseVoice ── */
  const SR = window.SpeechRecognition || window.webkitSpeechRecognition;
  let mediaStream = null;
  let audioCtx = null;
  let sourceNode = null;
  let processor = null;
  let recordChunks = [];
  let recording = false;
  let recordTimer = null;
  let micLevel = 0;
  let vadHasVoice = false;
  let vadSilenceFrames = 0;
  let vadNoSpeechFrames = 0;
  let autoStopPending = false;
  const VAD_RMS = 0.01;
  const VAD_SILENCE_FRAMES = 14;
  const VAD_NO_SPEECH_FRAMES = 96;
  let listening = false;
  let recognition = null;
  let browserListening = false;
  let browserFinalText = "";
  let browserRecError = false;

  function setMicState(state) {
    listening = state === "recording" || state === "browser";
    if (state !== "recording") {
      micLevel = 0;
      els.mic.style.setProperty("--level", "0");
    }
    els.mic.classList.toggle("listening", state === "recording" || state === "browser");
    els.mic.classList.toggle("transcribing", state === "transcribing");
    els.mic.title =
      state === "recording"
        ? "点击停止并发送"
        : state === "transcribing"
          ? "正在识别…"
          : "点击说话（需要麦克风权限）";
    els.mic.setAttribute("aria-label", els.mic.title);
    els.sayInput.placeholder =
      state === "recording"
        ? "正在听……停顿约 1 秒自动发送"
        : state === "transcribing"
          ? "识别中……"
          : state === "browser"
            ? "浏览器识别中……"
            : "对她说点什么…";
  }

  function mergeChunks(chunks) {
    const total = chunks.reduce((n, c) => n + c.length, 0);
    const out = new Float32Array(total);
    let offset = 0;
    for (const chunk of chunks) {
      out.set(chunk, offset);
      offset += chunk.length;
    }
    return out;
  }

  function downsample(samples, fromRate, toRate) {
    if (fromRate === toRate || samples.length === 0) return samples;
    const ratio = fromRate / toRate;
    const length = Math.max(1, Math.round(samples.length / ratio));
    const out = new Float32Array(length);
    for (let i = 0; i < length; i += 1) {
      const start = Math.round(i * ratio);
      const end = Math.min(Math.round((i + 1) * ratio), samples.length);
      let sum = 0;
      let count = 0;
      for (let j = start; j < end; j += 1) {
        sum += samples[j];
        count += 1;
      }
      out[i] = count ? sum / count : 0;
    }
    return out;
  }

  function encodeWav(samples, sampleRate) {
    const buffer = new ArrayBuffer(44 + samples.length * 2);
    const view = new DataView(buffer);
    const write = (offset, text) => {
      for (let i = 0; i < text.length; i += 1) view.setUint8(offset + i, text.charCodeAt(i));
    };
    write(0, "RIFF");
    view.setUint32(4, 36 + samples.length * 2, true);
    write(8, "WAVE");
    write(12, "fmt ");
    view.setUint32(16, 16, true);
    view.setUint16(20, 1, true);
    view.setUint16(22, 1, true);
    view.setUint32(24, sampleRate, true);
    view.setUint32(28, sampleRate * 2, true);
    view.setUint16(32, 2, true);
    view.setUint16(34, 16, true);
    write(36, "data");
    view.setUint32(40, samples.length * 2, true);
    let offset = 44;
    for (let i = 0; i < samples.length; i += 1) {
      const s = Math.max(-1, Math.min(1, samples[i]));
      view.setInt16(offset, s < 0 ? s * 0x8000 : s * 0x7fff, true);
      offset += 2;
    }
    return new Blob([view], { type: "audio/wav" });
  }

  function cleanupRecorder() {
    try {
      if (processor) processor.disconnect();
      if (sourceNode) sourceNode.disconnect();
    } catch (err) {
      /* ignore */
    }
    if (mediaStream) {
      mediaStream.getTracks().forEach((track) => track.stop());
    }
    if (audioCtx) {
      audioCtx.close().catch(() => {});
    }
    processor = null;
    sourceNode = null;
    mediaStream = null;
    audioCtx = null;
    micLevel = 0;
    els.mic.style.setProperty("--level", "0");
  }

  async function startRecording() {
    if (!navigator.mediaDevices || !navigator.mediaDevices.getUserMedia) {
      throw new Error("浏览器不支持麦克风录音");
    }
    mediaStream = await navigator.mediaDevices.getUserMedia({
      audio: {
        channelCount: 1,
        echoCancellation: true,
        noiseSuppression: true,
        autoGainControl: true,
      },
    });
    const AudioCtx = window.AudioContext || window.webkitAudioContext;
    audioCtx = new AudioCtx();
    if (audioCtx.state === "suspended") await audioCtx.resume();
    sourceNode = audioCtx.createMediaStreamSource(mediaStream);
    processor = audioCtx.createScriptProcessor(4096, 1, 1);
    recordChunks = [];
    vadHasVoice = false;
    vadSilenceFrames = 0;
    vadNoSpeechFrames = 0;
    autoStopPending = false;
    processor.onaudioprocess = (event) => {
      if (!recording || autoStopPending) return;
      const samples = event.inputBuffer.getChannelData(0);
      recordChunks.push(new Float32Array(samples));

      let sum = 0;
      for (let i = 0; i < samples.length; i += 1) sum += samples[i] * samples[i];
      const rms = Math.sqrt(sum / samples.length);
      // 麦克风外圈跟着说话音量呼吸：让人一眼看出"它在听"
      const level = Math.min(1, rms / 0.08);
      micLevel = micLevel * 0.65 + level * 0.35;
      els.mic.style.setProperty("--level", micLevel.toFixed(3));
      if (rms >= VAD_RMS) {
        vadHasVoice = true;
        vadSilenceFrames = 0;
        vadNoSpeechFrames = 0;
      } else if (vadHasVoice) {
        vadSilenceFrames += 1;
        if (vadSilenceFrames >= VAD_SILENCE_FRAMES) {
          autoStopPending = true;
          setTimeout(() => {
            if (recording) stopRecording();
          }, 0);
        }
      } else {
        vadNoSpeechFrames += 1;
        if (vadNoSpeechFrames >= VAD_NO_SPEECH_FRAMES) {
          autoStopPending = true;
          setTimeout(() => {
            if (recording) stopRecording(true);
          }, 0);
        }
      }
    };
    sourceNode.connect(processor);
    processor.connect(audioCtx.destination);
    recording = true;
    setMicState("recording");
    recordTimer = setTimeout(() => {
      if (recording) stopRecording();
    }, 20000);
  }

  async function stopRecording(noSpeech = false) {
    if (!recording) return;
    recording = false;
    autoStopPending = false;
    clearTimeout(recordTimer);
    const sampleRate = audioCtx ? audioCtx.sampleRate : 16000;
    const chunks = recordChunks;
    recordChunks = [];
    cleanupRecorder();

    if (noSpeech) {
      setMicState("idle");
      if (continuousMode) {
        setContinuousMode(false, { autoStart: false, announce: false });
        toast("没听到声音，连续对话先暂停");
      } else {
        toast("没听到声音，再按一次麦克风");
      }
      return;
    }

    setMicState("transcribing");

    const merged = mergeChunks(chunks);
    const pcm16k = downsample(merged, sampleRate, 16000);
    const wav = encodeWav(pcm16k, 16000);
    if (wav.size < 2400) {
      setMicState("idle");
      if (continuousMode) setContinuousMode(false, { autoStart: false, announce: false });
      toast("录音太短，再按一次多说两句");
      return;
    }

    try {
      const res = await fetch("/api/asr", {
        method: "POST",
        headers: { "Content-Type": "audio/wav" },
        body: wav,
      });
      const data = await res.json().catch(() => ({}));
      if (!res.ok) throw new Error(data.error || `识别服务 ${res.status}`);
      const text = String(data.text || "").trim();
      if (text) {
        els.sayInput.value = text;
        sendSay(text, true);
      } else {
        if (continuousMode) setContinuousMode(false, { autoStart: false, announce: false });
        toast("没听清，再说一次");
      }
    } catch (err) {
      setMicState("idle");
      toast("本地识别不可用，切到浏览器识别");
      startBrowserRecognition();
      return;
    }
    setMicState("idle");
  }

  function buildBrowserRecognition() {
    if (!SR) return null;
    const rec = new SR();
    rec.lang = "zh-CN";
    rec.interimResults = true;
    rec.continuous = false;
    rec.maxAlternatives = 1;

    rec.onstart = () => {
      browserRecError = false;
      browserListening = true;
      setMicState("browser");
    };

    rec.onresult = (event) => {
      let interim = "";
      for (let i = event.resultIndex; i < event.results.length; i += 1) {
        const piece = event.results[i][0].transcript;
        if (event.results[i].isFinal) browserFinalText += piece;
        else interim += piece;
      }
      els.sayInput.value = (browserFinalText + interim).trim();
    };

    rec.onerror = (event) => {
      browserRecError = true;
      if (event.error === "not-allowed" || event.error === "service-not-allowed") {
        toast("麦克风被拒绝，请在地址栏允许麦克风");
      } else if (event.error === "network") {
        toast("浏览器识别服务连不上，直接打字也行");
      } else if (event.error === "no-speech") {
        toast("没听到声音，再试一次");
      } else if (event.error !== "aborted") {
        toast(`语音识别失败：${event.error}`);
      }
    };

    rec.onend = () => {
      browserListening = false;
      setMicState("idle");
      const text = (browserFinalText || els.sayInput.value).trim();
      browserFinalText = "";
      if (!browserRecError && text) sendSay(text, true);
    };

    return rec;
  }

  function startBrowserRecognition() {
    if (!SR) {
      toast("这个浏览器不支持语音输入，直接打字吧");
      return;
    }
    stopSpeaking();
    recognition = recognition || buildBrowserRecognition();
    browserFinalText = "";
    browserRecError = false;
    try {
      recognition.start();
    } catch (err) {
      toast("麦克风正忙，稍等一下再试");
    }
  }

  function toggleMic() {
    if (els.mic.classList.contains("transcribing")) {
      toast("正在识别，稍等一下");
      return;
    }
    if (recording) {
      stopRecording();
      return;
    }
    if (browserListening) {
      if (recognition) recognition.stop();
      return;
    }
    stopSpeaking();
    startRecording().catch((err) => {
      setMicState("idle");
      const denied =
        err &&
        (err.name === "NotAllowedError" ||
          err.name === "PermissionDeniedError" ||
          err.name === "SecurityError");
      if (denied) {
        toast("麦克风被浏览器拦住了：点地址栏的麦克风图标允许后，再点一次麦克风", 9000);
        return;
      }
      toast("麦克风打不开，改用浏览器识别", 5000);
      startBrowserRecognition();
    });
  }

  /* ── 发送 ── */
  function wsReady() {
    return ws && ws.readyState === WebSocket.OPEN;
  }

  // 自己说的话先落在时间线上，不等服务端回声；回声到了再把“发送中”改成“你”
  const pendingUsers = [];

  function settlePendingUser(text) {
    const body = String(text || "").trim();
    const idx = pendingUsers.findIndex((p) => p.text === body);
    if (idx < 0) return false;
    const pending = pendingUsers.splice(idx, 1)[0];
    clearTimeout(pending.timer);
    pending.item.classList.remove("pending", "failed");
    const tag = pending.item.querySelector(".meta .tag");
    if (tag) tag.textContent = "你";
    return true;
  }

  function failPendingUser(pending) {
    const idx = pendingUsers.indexOf(pending);
    if (idx < 0) return;
    pendingUsers.splice(idx, 1);
    pending.item.classList.remove("pending");
    pending.item.classList.add("failed");
    const tag = pending.item.querySelector(".meta .tag");
    if (tag) tag.textContent = "未送达";
    cancelDialogueUser(pending.text);
    // 没送到就把原话放回输入框，别让人重打一遍
    if (!els.sayInput.value.trim()) {
      els.sayInput.value = pending.text;
      els.sayInput.focus();
    }
    toast("这条可能没送到，看看右上角的连接状态", 5000);
  }

  // 说完话到回应之间，给她一个"正在想"的过渡，别让页面看起来没反应
  let nextHintTimer = 0;
  function markWaiting() {
    clearTimeout(nextHintTimer);
    if (!dialogueState.user) return;
    dialogueState.waiting = true;
    renderDialogue();
  }

  function resetNextHint() {
    clearTimeout(nextHintTimer);
  }

  function sendSay(text, viaVoice = false) {
    const body = String(text || "").trim();
    if (!body) return;
    if (!wsReady()) {
      toast("还没连上，等一秒再发");
      return;
    }
    // 用户开口/打字就是打断：她正在朗读的那句先停下，别两个人同时说
    stopSpeaking();
    ws.send(JSON.stringify({ type: "say", text: body }));
    els.sayInput.value = "";
    // 只有这轮是语音说的，才在回复后自动续听；打字不偷偷开麦
    awaitVoiceReply = Boolean(continuousMode && viaVoice);
    setDialogueUser(body, Date.now() / 1000);
    const item = pushThought({ tag: "发送中", text: body, cls: "user pending", time: Date.now() });
    if (item) {
      const pending = { text: body, item, at: performance.now(), timer: 0 };
      pending.timer = setTimeout(() => failPendingUser(pending), 25000);
      pendingUsers.push(pending);
    }
    markWaiting();
  }

  function sendControl(target, cmd, arg) {
    if (!wsReady()) {
      toast("还没连上，等一秒再试");
      return;
    }
    ws.send(JSON.stringify({ type: "control", target, cmd, arg }));
  }

  /* ── WebSocket ── */
  function handle(msg) {
    const d = msg.data || {};
    switch (msg.type) {
      case "body":
        onBody(d);
        break;
      case "vitals":
        onVitals(d);
        break;
      case "thought":
        onThought(d);
        break;
      case "speech":
        onSpeech(d, Boolean(msg.snapshot));
        break;
      case "emotion":
        onEmotion(d);
        break;
      case "timeline_history": {
        // 刷新/重连：从历史里恢复「当前这一轮」（最近一条你说的话 + 她的回应），
        // 但右栏不展示历史长列表。
        const items = Array.isArray(d) ? d : d.items || [];
        const historyThoughts = [];
        let historyUser = null;
        for (const item of items) {
          const body = item?.data || {};
          if (item?.kind === "user") {
            const tText = cleanText(body.text);
            const tTs = dialogueTs(item.ts);
            if (tText && (!historyUser || tTs >= historyUser.ts)) {
              historyUser = { text: tText, ts: tTs };
            }
            const key = `u|${item.ts || 0}|${String(body.text || "").slice(0, 80)}`;
            if (seenTimeline.has(key)) continue;
            rememberTimeline(key);
            liveState.lastUserText = body.text || "";
            pushThought({ tag: "你", text: body.text, cls: "user", time: item.ts });
          } else if (item?.kind === "thought") {
            onThought(body, true);
            historyThoughts.push({ data: body, ts: dialogueTs(item.ts) });
          } else if (item?.kind === "pc_result") {
            // 电脑操作也是发生过的事，刷新后要留在意识流里
            const ok = Boolean(body.ok);
            const stopped = Boolean(body.stopped);
            pushThought({
              tag: stopped ? "停下了" : ok ? "办好了" : "没办成",
              text: String(body.summary || "").trim(),
              cls: stopped ? "pc stopped" : ok ? "pc done" : "pc fail",
              time: item.ts,
            });
          }
        }
        if (historyThoughts.length || historyUser) {
          const usable = historyThoughts
            .map((x) => ({ ...x, text: cleanText(x.data.text), response: x.data.utterance_type === "response" }))
            .filter((x) => x.text)
            .sort((a, b) => a.ts - b.ts);
          const latestResponse = [...usable].reverse().find((x) => x.response) || null;
          const nowSec = Date.now() / 1000;
          if (historyUser) {
            dialogueState.user = historyUser;
            if (latestResponse && latestResponse.ts >= historyUser.ts) {
              dialogueState.her = { text: latestResponse.text, ts: latestResponse.ts };
              dialogueState.waiting = false;
            } else if (nowSec - historyUser.ts < 45) {
              dialogueState.her = null;
              dialogueState.waiting = true;
            } else {
              // 只展示她真正的回应；超时后的自言自语留在心声卡，不冒充对话回复
              dialogueState.her = null;
              dialogueState.waiting = false;
            }
          }
        }
        renderDialogue();
        scrollToLatest();
        break;
      }
      case "user_said": {
        const text = String(d.text || "");
        const key = `u|${msg.ts || 0}|${text.slice(0, 80)}`;
        if (seenTimeline.has(key)) break;
        rememberTimeline(key);
        liveState.lastUserAt = performance.now();
        liveState.lastUserText = text;
        setDialogueUser(text, msg.ts);
        // 这句话已经乐观地画在时间线上了，回声只负责把“发送中”改成“你”
        if (!settlePendingUser(text)) {
          pushThought({ tag: "你", text, cls: "user", time: msg.ts });
        }
        break;
      }
      case "pc_proposal": {
        // 重连时会把最后一条提议当成快照重发；旧的确认条可能早就过期了，不能再弹
        if (msg.snapshot) break;
        const wasAtBottom = isNearBottom();
        showPcAsk(d);
        const requestText = [d.title, d.detail].filter(Boolean).join(" · ");
        // 界面点击/输入每步都有确认条，不在意识流里刷一串“请求”卡；
        // 关闭软件、派活这种一次性动作才留一张卡。
        if (requestText && String(d.kind || "") !== "ui") {
          pushThought({ tag: "请求", text: requestText, cls: "pc pending", time: msg.ts });
        }
        // 确认条会把意识流压矮一截，原本贴着底部的视野会突然“掉下去”；补回底部
        if (wasAtBottom) requestAnimationFrame(() => scrollToLatest());
        break;
      }
      case "pc_progress": {
        if (msg.snapshot) break;
        setPcBusy(d.summary || "正在操作…", Boolean(d.busy), d.id, Boolean(d.abortable));
        break;
      }
      case "pc_result": {
        if (msg.snapshot) break;
        setPcBusy("", false);
        if (pcPendingId) hidePcAsk();
        const ok = Boolean(d.ok);
        const stopped = Boolean(d.stopped);
        const summary = String(d.summary || "").trim() || "没有细节";
        pushThought({
          tag: stopped ? "停下了" : ok ? "办好了" : "没办成",
          text: summary,
          cls: stopped ? "pc stopped" : ok ? "pc done" : "pc fail",
          time: msg.ts,
        });
        toast((stopped ? "停下了：" : ok ? "做好啦：" : "没做成：") + summary, 4200);
        const announceText = String(d.announce_text || "").trim();
        if (
          announceText &&
          ttsEnabled &&
          !document.hidden &&
          !els.mic.classList.contains("listening") &&
          !currentAudio &&
          !document.body.classList.contains("speaking")
        ) {
          // 后台任务跑完时，用她的声音说一句短话；详细结果留在卡片里
          onSpeech(
            { text: announceText, utterance_type: "proactive", volume: 0.78, rate: 1 },
            false
          );
        }
        break;
      }
      case "pc_decision":
        if (pcPendingId && pcPendingId === String(d.id || "")) hidePcAsk();
        break;
            case "peer_state": {
        // 只显示附近有谁：不展示对端的内部状态或记忆
        if (!els.peerPresence || !els.peerText) break;
        const peers = Array.isArray(d.active) ? d.active : [];
        if (!peers.length) {
          els.peerPresence.hidden = true;
          break;
        }
        const names = peers.slice(0, 2).map((p) => String(p.display_name || p.agent_id || "同伴")).join("、");
        els.peerText.textContent = peers.length === 1
          ? `${names} 也在线`
          : `${names} 等 ${peers.length} 个同伴在线`;
        els.peerPresence.hidden = false;
        break;
      }case "desktop_context": {
        // 她注意到你在用什么软件 / 你离开又回来：只显示应用名，不显示文档内容
        if (!els.presence || !els.presenceText) break;
        const minutes = Number(d.minutes || 0);
        els.presence.dataset.state = d.away ? "away" : d.back ? "back" : "at";
        if (d.away) {
          els.presenceText.textContent = minutes ? `你离开了 ${minutes} 分钟` : "你不在电脑前";
          els.presence.hidden = false;
          break;
        }
        const app = String(d.app || "").trim();
        if (!app) break;
        const cat = String(d.category || "").trim();
        const who = `你正在用 ${app}` + (cat ? ` · ${cat}` : "");
        els.presenceText.textContent = d.back && minutes ? `你回来了（离开 ${minutes} 分钟）· ${who}` : who;
        els.presence.hidden = false;
        break;
      }
      default:
        break;
    }
  }

  function connect() {
    setConn("connecting");
    const proto = location.protocol === "https:" ? "wss" : "ws";
    ws = new WebSocket(`${proto}://${location.host}/ws`);

    ws.onopen = () => setConn("online");

    ws.onmessage = (event) => {
      let msg;
      try {
        msg = JSON.parse(event.data);
      } catch (err) {
        return;
      }
      handle(msg);
    };

    ws.onclose = () => {
      setConn("offline");
      setPcBusy("", false);
      clearTimeout(reconnectTimer);
      reconnectTimer = setTimeout(connect, 2000);
    };

    ws.onerror = () => {
      if (ws) ws.close();
    };
  }

  /* ── 事件绑定 ── */
  function setTelemetryFrozen(next, announce = true) {
    telemetryFrozen = Boolean(next);
    if (els.freezeVitals) {
      els.freezeVitals.textContent = telemetryFrozen ? "恢复" : "定格";
      els.freezeVitals.classList.toggle("on", telemetryFrozen);
      els.freezeVitals.setAttribute("aria-pressed", telemetryFrozen ? "true" : "false");
      els.freezeVitals.title = telemetryFrozen
        ? "恢复实时体征；意识流会继续流动"
        : "定格体征数字；意识流继续流动";
    }
    if (!telemetryFrozen) {
      if (liveState.body) paintBody(liveState.body);
      if (liveState.vitals) paintVitals(liveState.vitals);
    }
    if (announce) toast(telemetryFrozen ? "体征已定格，意识流仍在继续" : "体征恢复实时刷新");
  }

  if (els.freezeVitals) {
    els.freezeVitals.addEventListener("click", () => setTelemetryFrozen(!telemetryFrozen));
    setTelemetryFrozen(false, false);
  }

  if (els.memoryRefresh) {
    els.memoryRefresh.addEventListener("click", refreshMemoryThemes);
  }
  if (els.memoryGlobalSearch) {
    els.memoryGlobalSearch.addEventListener("click", openGlobalMemoryDrawer);
  }
  if (els.memoryManage) {
    els.memoryManage.addEventListener("click", () => setMemoryManageMode(!memoryManageMode));
  }
  if (els.memoryUndo) {
    els.memoryUndo.addEventListener("click", undoMemoryTheme);
  }
  if (els.memoryDrawerClose) {
    els.memoryDrawerClose.addEventListener("click", closeMemoryDrawer);
  }
  if (els.memoryDrawerExport) {
    els.memoryDrawerExport.addEventListener("click", exportMemoryDrawer);
  }
  if (els.memoryDrawerSearch) {
    els.memoryDrawerSearch.addEventListener("input", (event) => {
      if (event.isComposing) return;
      scheduleMemoryDrawerSearch();
    });
    els.memoryDrawerSearch.addEventListener("keydown", (event) => {
      if (event.isComposing) return;
      if (event.key === "Enter") {
        event.preventDefault();
        applyMemoryDrawerSearch();
      } else if (event.key === "Escape" && els.memoryDrawerSearch.value) {
        event.preventDefault();
        event.stopPropagation();
        els.memoryDrawerSearch.value = "";
        memoryDrawerQuery = "";
        memoryDrawerSort = "time";
        updateMemorySearchClear();
        updateMemorySortControl();
        reloadMemoryDrawer();
      }
    });
  }
  if (els.memoryDrawerSearchClear) {
    els.memoryDrawerSearchClear.addEventListener("click", () => {
      if (!els.memoryDrawerSearch) return;
      els.memoryDrawerSearch.value = "";
      memoryDrawerQuery = "";
      memoryDrawerSort = "time";
      updateMemorySearchClear();
      updateMemorySortControl();
      reloadMemoryDrawer();
      els.memoryDrawerSearch.focus();
    });
  }
  if (els.memoryDrawerRange) {
    els.memoryDrawerRange.addEventListener("change", () => {
      const next = ["all", "24h", "7d", "30d"].includes(els.memoryDrawerRange.value)
        ? els.memoryDrawerRange.value
        : "all";
      if (next === memoryDrawerRange) return;
      memoryDrawerRange = next;
      updateMemoryRangeControl();
      reloadMemoryDrawer();
    });
  }
  if (els.memoryDrawerSort) {
    els.memoryDrawerSort.addEventListener("click", (event) => {
      const button = event.target.closest("button[data-sort]");
      if (!button || !memoryDrawerQuery) return;
      const next = button.dataset.sort === "relevance" ? "relevance" : "time";
      if (next === memoryDrawerSort) return;
      memoryDrawerSort = next;
      updateMemorySortControl();
      reloadMemoryDrawer();
    });
  }
  if (els.memoryOverlay) {
    els.memoryOverlay.addEventListener("click", (event) => {
      if (event.target === els.memoryOverlay) closeMemoryDrawer();
    });
  }
  if (els.memoryDrawerMore) {
    els.memoryDrawerMore.addEventListener("click", () => loadMemoryDrawerPage(false));
  }
  document.addEventListener("keydown", (event) => {
    if (event.key === "Escape" && els.memoryOverlay && !els.memoryOverlay.hidden) {
      closeMemoryDrawer();
    }
  });

  if (els.vitalsToggle && els.vitals) {
    els.vitalsToggle.addEventListener("click", () => {
      const opening = els.vitals.hidden;
      els.vitals.hidden = !opening;
      els.vitalsToggle.textContent = opening ? "收起" : "数据";
      els.vitalsToggle.setAttribute("aria-expanded", String(opening));
    });
  }

  els.send.addEventListener("click", () => sendSay(els.sayInput.value));
  document.querySelectorAll(".dialogue-prompts [data-prompt]").forEach((btn) => {
    btn.addEventListener("click", () => {
      if (!els.sayInput) return;
      els.sayInput.value = btn.dataset.prompt || btn.textContent.trim();
      els.sayInput.focus();
      els.sayInput.setSelectionRange(els.sayInput.value.length, els.sayInput.value.length);
    });
  });
  els.sayInput.addEventListener("keydown", (e) => {
    if (e.key === "Enter") {
      e.preventDefault();
      sendSay(els.sayInput.value);
    }
  });
  els.mic.addEventListener("click", toggleMic);
  document.addEventListener("visibilitychange", () => {
    if (document.hidden) stopBargeMonitor();
  });

  if (els.thoughts) {
    els.thoughts.addEventListener("scroll", updateJump, { passive: true });
    window.addEventListener("resize", updateJump);
  }
  if (els.streamJump) {
    els.streamJump.addEventListener("click", () => scrollToLatest("smooth"));
  }

  els.ttsToggle.checked = ttsEnabled;
  els.ttsToggle.addEventListener("change", () => {
    ttsEnabled = els.ttsToggle.checked;
    localStorage.setItem("animat.tts", ttsEnabled ? "1" : "0");
    if (!ttsEnabled) stopSpeaking();
  });

  if (els.continuousToggle) {
    els.continuousToggle.checked = continuousMode;
    document.body.classList.toggle("continuous-on", continuousMode);
    els.continuousToggle.addEventListener("change", () => {
      setContinuousMode(els.continuousToggle.checked);
    });
  }

  els.voiceSelect.addEventListener("change", () => {
    voiceId = els.voiceSelect.value;
    localStorage.setItem("animat.voice", voiceId);
    stopSpeaking();
    toast("声音已切换");
  });

  if (els.previewVoice) {
    els.previewVoice.addEventListener("click", () => {
      const opt = els.voiceSelect.options[els.voiceSelect.selectedIndex];
      toast(`试听：${opt ? opt.textContent : "当前音色"}`);
      speak("你好，我是 Animat。很高兴能这样跟你说话。", 1.0, 0.9, true);
    });
  }

  window.addEventListener("beforeunload", () => {
    clearTimeout(continuousTimer);
    if (recording) cleanupRecorder();
    if (browserListening && recognition) recognition.stop();
    if (ws) ws.close();
  });

  setMood("");
  loadVoiceCatalog();
  loadMemoryThemes();
  loadDreamLog();
  setInterval(loadMemoryThemes, 60000);
  setInterval(loadDreamLog, 60000);
  setInterval(renderInnerCard, 900);
  connect();
})();
