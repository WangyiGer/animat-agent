/* State-driven body language for the LIVE avatar.
 * Reads window.NLB_LIVE (filled by app.js) and layers contextual motion over
 * the base VRM pose without touching the bundled renderer.
 */
(() => {
  "use strict";

  const NS = (window.NLB_AVATAR_ACTIONS = window.NLB_AVATAR_ACTIONS || {});
  let pendingAction = "";
  const clamp = (n, lo, hi) => Math.max(lo, Math.min(hi, n));
  const num = (v, fallback = 0) => {
    const n = Number(v);
    return Number.isFinite(n) ? n : fallback;
  };
  const damp = (current, target, lambda, dt) =>
    target + (current - target) * Math.exp(-lambda * dt);

  const ACTIONS = {
    soothe: {
      label: "抱住自己 · 自我安抚",
      duration: 6.4,
      arms: {
        leftUpperArm: [0, -1.2, 0.8],
        leftLowerArm: [-0.6, -1.2, -1.2],
        rightUpperArm: [0, 0, -1.15],
        rightLowerArm: [0, -0.12, 0],
      },
      chestX: 0.045,
      spineX: 0.025,
      neckX: 0.14,
      neckZ: -0.09,
      lookY: -0.32,
      headRawX: -0.13,
      tremble: 0.0055,
      breath: 0.72,
    },
    shiver: {
      label: "缩肩 · 轻微发抖",
      duration: 3.2,
      arms: {
        leftUpperArm: [0, -1.2, 0.8],
        leftLowerArm: [-1.2, -1.2, -1.2],
        rightUpperArm: [0, 0, -1.15],
        rightLowerArm: [0, -0.12, 0],
      },
      chestX: 0.04,
      spineX: 0.028,
      neckX: 0.075,
      neckZ: -0.02,
      lookY: -0.035,
      headRawX: -0.08,
      tremble: 0.032,
      breath: 1.55,
    },
    lookAround: {
      label: "张望 · 环顾四周",
      duration: 5.2,
      chestX: 0.008,
      neckX: -0.01,
      neckZ: 0,
      lookY: 0.01,
      tremble: 0,
      breath: 1.08,
      sweep: 0.56,
    },
    guard: {
      label: "抱臂 · 警觉",
      duration: 4.4,
      arms: {
        leftUpperArm: [0, -1.2, 0.8],
        leftLowerArm: [-1.2, -1.2, -1.2],
        rightUpperArm: [0, 0, -1.15],
        rightLowerArm: [0, -0.12, 0],
      },
      chestX: 0.075,
      spineX: 0.045,
      neckX: -0.025,
      neckZ: -0.02,
      lookY: 0.025,
      tremble: 0.0025,
      breath: 1.4,
    },
    soften: {
      label: "抬手按胸口 · 放缓",
      duration: 4.8,
      arms: {
        leftUpperArm: [0, -1.2, 0.8],
        leftLowerArm: [-0.6, -1.2, -1.2],
        rightUpperArm: [0, 0, -1.15],
        rightLowerArm: [0, -0.12, 0],
      },
      chestX: 0.022,
      spineX: 0.014,
      neckX: 0.01,
      neckZ: 0.08,
      lookY: 0.005,
      headRawX: -0.04,
      tremble: 0,
      breath: 0.9,
    },
    breathe: {
      label: "深呼吸 · 抬头",
      duration: 3.8,
      chestX: -0.032,
      spineX: -0.02,
      neckX: -0.045,
      neckZ: 0.015,
      lookY: 0.055,
      headRawX: 0.055,
      tremble: 0,
      breath: 0.72,
    },
    perk: {
      label: "抬头 · 注意到你",
      duration: 1.15,
      chestX: -0.018,
      spineX: -0.008,
      neckX: -0.035,
      neckZ: 0.005,
      lookY: 0.035,
      headRawX: 0.05,
      tremble: 0,
      breath: 0.9,
    },
    bounce: {
      label: "轻轻晃肩 · 试探",
      duration: 3.2,
      chestX: 0.005,
      spineX: 0.004,
      neckX: 0.012,
      neckZ: 0.028,
      lookY: 0.02,
      tremble: 0,
      breath: 1.15,
      bounce: 0.006,
    },
  };

  let avatar = null;
  let vrm = null;
  let bones = null;
  let base = null;
  let lookBase = null;
  let cameraBaseY = null;
  let action = null;
  let lastActionType = "";
  let t = 0;
  let nextActionAt = 1.4;
  let booted = false;
  let ui = null;
  let uiText = null;
  let blinkTimes = [];
  let nextBlinkAt = 2.2;
  let attentionUntil = 0;
  let lastUserAt = 0;
  let lastSeenUserAt = 0;
  let lastMood = "";
  let lastBattery = null;
  let retryTimer = null;

  function readState() {
    const live = window.NLB_LIVE || {};
    const body = live.body || {};
    const vitals = live.vitals || {};
    let mood = "";
    const raw = live.emotion && (live.emotion.dominant_emotion || live.emotion.dominant || live.emotion.emotion);
    if (raw && typeof raw === "object") {
      mood = raw.value || raw.name || raw.circuit || raw.type || "";
    } else if (raw) {
      mood = raw;
    }
    if (!mood) mood = document.querySelector("#emotionBadge")?.dataset.mood || "";
    mood = String(mood).toLowerCase();

    const vital = (key, fallback = 100) => {
      const v = Number(vitals[key]);
      return Number.isFinite(v) ? clamp(v, 0, 100) : fallback;
    };

    return {
      battery: num(body.battery_pct, num(document.querySelector("#batteryVal")?.textContent, 100)),
      temp: num(body.temperature, 37),
      tilt: num(body.imu_tilt_deg, 0),
      charging: Boolean(body.charging),
      viability: vital("viability"),
      integrity: vital("integrity"),
      affiliation: vital("affiliation"),
      competence: vital("competence"),
      exploration: vital("exploration"),
      mood,
      speaking: document.body.classList.contains("speaking"),
      lastUserAt: num(live.lastUserAt, 0),
      thought: String(live.thought?.text || ""),
    };
  }

  function ensureUI() {
    const scene = document.getElementById("avatarScene");
    if (!scene || ui) return;
    ui = document.createElement("div");
    ui.className = "avatar-action";
    ui.setAttribute("aria-live", "polite");
    ui.innerHTML = "<i></i><span></span>";
    scene.appendChild(ui);
    uiText = ui.querySelector("span");
  }

  function setLabel(text) {
    if (!ui || !uiText) return;
    if (text) {
      uiText.textContent = text;
      ui.classList.add("on");
    } else {
      ui.classList.remove("on");
    }
  }

  function chooseAction(s) {
    if (s.battery < 18 || s.temp < 35.2) return "shiver";
    if (s.mood === "rage" || s.mood === "anger" || s.mood === "disgust") return "guard";
    if (s.mood === "panic" || s.mood === "fear" || s.mood === "sorrow" || s.mood === "grief" || s.affiliation < 18) {
      if (lastActionType === "soothe" && Math.random() < 0.52) return "lookAround";
      return "soothe";
    }
    if (s.mood === "care" || s.mood === "trust") return "soften";
    if (s.mood === "seeking" || s.mood === "surprise" || s.exploration < 18) return "lookAround";
    if (s.mood === "play" || s.mood === "joy" || s.mood === "happy") return "bounce";
    if (s.charging) return "breathe";
    return lastActionType === "lookAround" ? "breathe" : "lookAround";
  }

  function startAction(name, force = false) {
    const def = ACTIONS[name];
    if (!def) return false;
    if (action && action.name === name && !force) return false;
    action = {
      name,
      def,
      elapsed: 0,
      duration: def.duration,
      weight: 0,
      ending: false,
      lookX: 0,
      headYaw: 0,
      lookY: def.lookY || 0,
      phase: 0,
    };
    lastActionType = name;
    nextActionAt = t + def.duration + 2.4 + Math.random() * 3.8;
    setLabel(def.label);
    NS.current = name;
    return true;
  }

  function finishAction() {
    action = null;
    NS.current = "";
    setLabel("");
    nextActionAt = t + 2.2 + Math.random() * 3.6;
  }

  function setPoseBone(name, target, weight, dt, tremble = 0) {
    const b = bones[name];
    const b0 = base[name];
    if (!b || !b0) return;
    const tx = b0.x + (target[0] - b0.x) * weight;
    const ty = b0.y + (target[1] - b0.y) * weight;
    const tz = b0.z + (target[2] - b0.z) * weight;
    b.rotation.x = damp(b.rotation.x, tx, 7, dt);
    b.rotation.y = damp(b.rotation.y, ty, 7, dt);
    b.rotation.z = damp(
      b.rotation.z,
      tz + Math.sin(t * 29.5) * tremble,
      7,
      dt,
    );
  }

  function updateAction(dt, s) {
    if (!action && t >= nextActionAt) {
      startAction(chooseAction(s));
    }
    if (!action) return;

    action.elapsed += dt;
    const def = action.def;
    const isEnding = action.elapsed >= action.duration;
    const targetWeight = isEnding ? 0 : 1;
    action.weight = damp(action.weight, targetWeight, isEnding ? 4.5 : 7, dt);

    if (def.sweep) {
      const p = clamp(action.elapsed / Math.max(0.001, action.duration), 0, 1);
      action.lookX = Math.sin(p * Math.PI * 2) * def.sweep;
      action.headYaw = Math.sin(p * Math.PI * 2) * 0.34;
    } else {
      action.lookX = 0;
      action.headYaw = 0;
    }

    if (isEnding && action.weight < 0.018) {
      finishAction();
      return;
    }

    const w = action.weight;
    const tremble = (def.tremble || 0) * w;
    const armTremble = tremble * 0.55;

    // Arm pose: absolute target, smoothly blended from the base pose.
    for (const name of ["leftUpperArm", "rightUpperArm", "leftLowerArm", "rightLowerArm"]) {
      const target = def.arms?.[name] || [
        base[name].x,
        base[name].y,
        base[name].z,
      ];
      setPoseBone(name, target, w, dt, armTremble);
    }

    // Small idle offsets on the arms when no action is crossing them.
    if (!def.arms) {
      const l = base.leftUpperArm;
      const r = base.rightUpperArm;
      const breath = Math.sin(t * 1.35 * Math.PI * 2);
      setPoseBone("leftUpperArm", [l.x + 0.008 * breath, l.y, l.z + 0.006 * breath], 1, dt, 0);
      setPoseBone("rightUpperArm", [r.x + 0.008 * breath, r.y, r.z - 0.006 * breath], 1, dt, 0);
    }

    // Chest / spine / neck are additive because the base renderer rewrites
    // these bones before this function runs.
    const breathRate =
      (def.breath || 1.1) *
      (s.mood === "panic" || s.mood === "fear" ? 1.22 : s.mood === "rage" ? 1.1 : 1);
    const breathAmp = def.tremble > 0.006 ? 0.018 : def.breath < 0.9 ? 0.017 : 0.013;
    const breath = Math.sin(t * breathRate * Math.PI * 2);
    if (bones.chest) {
      bones.chest.rotation.x += breath * breathAmp * 0.55 + (def.chestX || 0) * w;
      bones.chest.rotation.y = base.chest.y + (action.headYaw || 0) * 0.18;
      bones.chest.rotation.z =
        base.chest.z + Math.sin(t * 28.5) * tremble;
      if (def.bounce) bones.chest.rotation.x += Math.sin(t * 3.2) * def.bounce * w;
    }
    if (bones.spine) {
      bones.spine.rotation.x += breath * breathAmp * 0.35 + (def.spineX || 0) * w;
      bones.spine.rotation.y = base.spine.y + (action.headYaw || 0) * 0.1;
      bones.spine.rotation.z = base.spine.z + Math.sin(t * 0.23) * 0.004;
    }
    if (bones.neck) {
      bones.neck.rotation.x += (def.neckX || 0) * w + Math.sin(t * 28.5) * tremble * 0.5;
      bones.neck.rotation.y =
        base.neck.y +
        Math.sin(t * 0.27) * 0.026 +
        (def.sweep ? action.lookX * 0.11 : 0);
      bones.neck.rotation.z =
        base.neck.z + (def.neckZ || 0) * w + Math.sin(t * 27.3) * tremble * 0.25;
    }
    if (bones.head) {
      bones.head.rotation.z = base.head.z + (def.neckZ || 0) * w * 0.9;
    }

    // Weight shift from side to side; tiny enough to read as life, not drift.
    if (bones.hips) {
      const sway = Math.sin(t * 0.21);
      const hipTarget = base.hips.z + sway * 0.007 * (s.mood === "panic" ? 0.4 : 1);
      bones.hips.rotation.z = damp(bones.hips.rotation.z, hipTarget, 3.2, dt);
    }

    if (def.attention) {
      attentionUntil = Math.max(attentionUntil, t + def.attention);
    }
  }

  function updateLook(dt, s) {
    if (!lookBase || !vrm?.lookAt?.target) return;
    let x = Math.sin(t * 0.18) * 0.022;
    let y = Math.sin(t * 0.27) * 0.008;
    if (t < attentionUntil) {
      x = 0;
      y = 0.04;
    }
    if (action) {
      x += action.lookX * action.weight;
      y += action.lookY * action.weight;
    }
    const target = vrm.lookAt.target;
    target.position.x = lookBase.x + x;
    target.position.y = lookBase.y + y;
    target.position.z = lookBase.z;
    target.updateWorldMatrix(true, false);
  }

  function updateBlink() {
    if (t >= nextBlinkAt) {
      blinkTimes = [t];
      if (Math.random() < 0.26) blinkTimes.push(t + 0.21);
      nextBlinkAt = t + 2.2 + Math.random() * 4.8;
    }
    let value = 0;
    for (const start of blinkTimes) {
      const p = (t - start) / 0.16;
      if (p >= 0 && p < 1) value = Math.max(value, Math.sin(p * Math.PI));
    }
    if (blinkTimes.length && t - blinkTimes[blinkTimes.length - 1] > 0.45) blinkTimes = [];
    vrm?.expressionManager?.setValue("blink", value);
  }

  function updateSpeechNods(s) {
    if (!s.speaking || !bones) return;
    if (bones.chest) bones.chest.rotation.x += Math.sin(t * 10.5) * 0.0035;
    if (bones.neck) {
      bones.neck.rotation.x += Math.sin(t * 10.5 + 0.6) * 0.007;
      bones.neck.rotation.z += Math.sin(t * 8.2 + 0.4) * 0.004;
    }
  }

  function applyIdle(dt, s) {
    if (!bones) return;
    const breath = Math.sin(t * 1.35 * Math.PI * 2);
    const sway = Math.sin(t * 0.21);
    if (bones.chest) {
      bones.chest.rotation.x += breath * 0.017;
      bones.chest.rotation.z = base.chest.z + sway * 0.007;
    }
    if (bones.spine) {
      bones.spine.rotation.x += breath * 0.009;
      bones.spine.rotation.z = base.spine.z - sway * 0.005;
    }
    if (bones.neck) {
      bones.neck.rotation.y = base.neck.y + Math.sin(t * 0.27) * 0.038;
      bones.neck.rotation.z = base.neck.z + Math.sin(t * 0.19) * 0.016;
      bones.neck.rotation.x += Math.sin(t * 0.47) * 0.008;
    }
    if (bones.head) {
      bones.head.rotation.z = base.head.z + Math.sin(t * 0.31) * 0.014;
    }
    if (bones.hips) {
      bones.hips.rotation.z = damp(
        bones.hips.rotation.z,
        base.hips.z + sway * 0.01 * (s.mood === "panic" ? 0.5 : 1),
        3.2,
        dt,
      );
    }
    if (bones.leftUpperArm && bones.rightUpperArm) {
      const l = base.leftUpperArm;
      const r = base.rightUpperArm;
      setPoseBone("leftUpperArm", [l.x + breath * 0.01, l.y, l.z + breath * 0.007], 1, dt, 0);
      setPoseBone("rightUpperArm", [r.x + breath * 0.01, r.y, r.z - breath * 0.007], 1, dt, 0);
    }
    if (bones.leftLowerArm && bones.rightLowerArm) {
      const l = base.leftLowerArm;
      const r = base.rightLowerArm;
      const armSway = Math.sin(t * 0.7);
      setPoseBone("leftLowerArm", [l.x, l.y + armSway * 0.018, l.z], 1, dt, 0);
      setPoseBone("rightLowerArm", [r.x, r.y - armSway * 0.018, r.z], 1, dt, 0);
    }
  }

  function applyRawHead() {
    if (!action || !vrm?.humanoid) return;
    const rawHead = vrm.humanoid.getRawBoneNode?.("head");
    if (!rawHead) return;
    const def = action.def;
    const w = action.weight;
    if (def.headRawX) rawHead.rotation.x += def.headRawX * w;
    if (window.__avatarHeadPitch) rawHead.rotation.x += window.__avatarHeadPitch;
    if (def.headRawY) rawHead.rotation.y += def.headRawY * w;
    if (def.headRawZ) rawHead.rotation.z += def.headRawZ * w;
    if (action.headYaw) rawHead.rotation.y += action.headYaw * w;
  }

  function tick(dt) {
    if (!booted || !bones) return;
    t += dt;
    const s = readState();

    if (lastUserAt <= 0 && s.lastUserAt > 0) lastUserAt = s.lastUserAt / 1000;
    if (s.lastUserAt > 0) {
      const userAt = s.lastUserAt / 1000;
      if (userAt > lastSeenUserAt + 0.02) {
        lastSeenUserAt = userAt;
        attentionUntil = t + 1.15;
        if (action?.name === "soothe" || action?.name === "guard") {
          // Let the current self-soothing pose finish; attention is shown
          // through the look target and a fresh blink.
          blinkTimes = [t];
        } else if (!action || action.name === "breathe") {
          startAction("perk");
        }
      }
    }

    if (s.mood && s.mood !== lastMood) {
      lastMood = s.mood;
      if (!action && (s.mood === "panic" || s.mood === "rage" || s.mood === "fear")) {
        nextActionAt = Math.min(nextActionAt, t + 0.75);
      }
    }
    if (lastBattery !== null && s.battery <= 18 && lastBattery > 18 && !action) {
      startAction("shiver");
    }
    lastBattery = s.battery;

    updateAction(dt, s);
    if (!action) applyIdle(dt, s);
    updateLook(dt, s);
    updateBlink();
    updateSpeechNods(s);

    if (cameraBaseY !== null && avatar?.camera) {
      // The polishing layer may want a slightly higher portrait framing.
      const cameraY = Number.isFinite(window.__avatarCameraY)
        ? window.__avatarCameraY
        : cameraBaseY;
      avatar.camera.position.y = cameraY + Math.sin(t * 0.33) * 0.005;
    }
  }

  NS.actions = Object.keys(ACTIONS);
  NS.trigger = (name) => {
    if (!ACTIONS[name]) return false;
    if (!booted) {
      pendingAction = name;
      return true;
    }
    return startAction(name, true);
  };
  NS.getState = () => readState();
  NS.getCurrent = () => action?.name || "";
  NS.debug = () => ({
    t: +t.toFixed(2),
    action: action
      ? {
          name: action.name,
          elapsed: +action.elapsed.toFixed(2),
          duration: action.duration,
          weight: +action.weight.toFixed(3),
          lookX: +action.lookX.toFixed(3),
        }
      : null,
  });

  function boot() {
    if (booted) return;
    const a = window.__animatAvatar;
    if (!a || !a.vrm?.humanoid) {
      setTimeout(boot, 180);
      return;
    }
    const h = a.vrm.humanoid;
    const names = {
      hips: "hips",
      spine: "spine",
      chest: "chest",
      upperChest: "upperChest",
      neck: "neck",
      head: "head",
      leftShoulder: "leftShoulder",
      rightShoulder: "rightShoulder",
      leftUpperArm: "leftUpperArm",
      rightUpperArm: "rightUpperArm",
      leftLowerArm: "leftLowerArm",
      rightLowerArm: "rightLowerArm",
      leftHand: "leftHand",
      rightHand: "rightHand",
    };
    bones = {};
    for (const [key, boneName] of Object.entries(names)) {
      bones[key] = h.getNormalizedBoneNode(boneName) || null;
    }
    if (!bones.leftUpperArm || !bones.rightUpperArm || !bones.chest) {
      setTimeout(boot, 250);
      return;
    }
    base = {};
    for (const [key, bone] of Object.entries(bones)) {
      if (!bone) continue;
      base[key] = { x: bone.rotation.x, y: bone.rotation.y, z: bone.rotation.z };
    }
    lookBase = a.vrm.lookAt?.target?.position
      ? { ...a.vrm.lookAt.target.position }
      : null;
    cameraBaseY = a.camera?.position?.y ?? null;
    ensureUI();
    if (action) setLabel(action.def.label);
    else setLabel("");
    booted = true;
    clearTimeout(retryTimer);
    try {
      sessionStorage.removeItem("animat.avatarRetry");
    } catch {}

    const originalUpdate = a.vrm.update.bind(a.vrm);
    a.vrm.update = (dt) => {
      tick(Math.min(num(dt, 0), 0.05));
      originalUpdate(dt);
      applyRawHead();
    };

    if (pendingAction) {
      const queued = pendingAction;
      pendingAction = "";
      startAction(queued, true);
    }
    console.log("[avatar-actions] ready", {
      actions: Object.keys(ACTIONS),
      height: a.vrm.meta?.metaVersion,
    });
  }

  retryTimer = setTimeout(() => {
    if (booted) return;
    if (document.body.dataset.avatar !== "error") return;
    try {
      if (window.top === window && sessionStorage.getItem("animat.avatarRetry") !== "1") {
        sessionStorage.setItem("animat.avatarRetry", "1");
        location.reload();
      }
    } catch {}
  }, 12000);

  if (document.readyState === "loading") {
    document.addEventListener("DOMContentLoaded", boot, { once: true });
  } else {
    boot();
  }
})();
