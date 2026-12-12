(() => {
  const apply = () => {
    const a = window.__animatAvatar;
    if (!a || !a.camera || !a.renderer || !a.vrm) return false;

    // Portrait framing follows the model's head so taller realistic avatars stay in frame.
    const cam = a.camera;
    const head = a.vrm.humanoid?.getNormalizedBoneNode?.('head');
    const hp = cam.position.clone();
    if (head) head.getWorldPosition(hp);
    const headY = head ? hp.y : 1.19;
    // Photoreal MetaPerson avatars are taller and need a slightly gentler look.
    const isReal = a.vrm.meta?.title === 'MetaPerson Avatar' || headY > 1.45;
    window.__avatarHeadPitch = isReal ? 0.02 : 0;
    const z = headY * 0.82;
    window.__avatarCameraY = headY - 0.03;
    cam.position.set(z * 0.10, headY - 0.03, z);
    cam.fov = 28;
    cam.updateProjectionMatrix();
    cam.lookAt(0, headY, 0);
    window.__nlbHeadY = headY;

    // Soft studio light: lower exposure, warmer key, gentler fill and rim.
    a.renderer.toneMappingExposure = isReal ? 0.94 : 0.88;
    const lights = [];
    a.scene.traverse((o) => { if (o.isLight) lights.push(o); });
    let di = 0;
    for (const light of lights) {
      if (light.isHemisphereLight) light.intensity = isReal ? 0.95 : 0.72;
      else if (light.isDirectionalLight) light.intensity = isReal
        ? [1.05, 0.9, 0.85][di++] ?? light.intensity
        : [1.35, 0.65, 1.35][di++] ?? light.intensity;
      else if (light.isPointLight) light.intensity = isReal ? 2.0 : 2.2;
    }

    // Give the face a painted, three-dimensional falloff instead of flat white.
    a.vrm.scene.traverse((o) => {
      if (!o.isMesh || !o.material) return;
      for (const m of (Array.isArray(o.material) ? o.material : [o.material])) {
        if (!m.name || !m.name.includes('SKIN')) continue;
        const face = m.name.includes('Face');
        m.shadingToonyFactor = face ? 0.42 : 0.40;
        m.shadingShiftFactor = -0.12;
      }
    });

    // A small resting smile only while the character is calm; other moods keep their own expression.
    const em = a.vrm.expressionManager;
    if (em && !em.__nlbSoftSmile) {
      const orig = em.setValue.bind(em);
      em.setValue = (name, value) => {
        if (isReal) {
          // Ember's 'happy' shape collapses the head mesh above ~0.15; keep it a soft smile.
          if (name === 'happy') value = Math.min(value, 0.10);
          if (name === 'relaxed') value = Math.min(value, 0.22);
          return orig(name, value);
        }
        const mood = (document.body.dataset.mood || '').toLowerCase();
        const calm = !mood || mood === 'calm' || mood === 'seeking';
        if (calm && name === 'relaxed') value = Math.max(value, 0.16);
        if (calm && name === 'happy') value = Math.max(value, 0.05);
        return orig(name, value);
      };
      em.__nlbSoftSmile = true;
    }

    // Lift contrast and warmth without washing out the skin.
    const canvas = document.getElementById('avatarCanvas');
    if (canvas) canvas.style.filter = isReal
      ? 'brightness(.98) contrast(1.03) saturate(1.08) sepia(.015)'
      : 'brightness(.92) contrast(1.08) saturate(1.16) sepia(.04)';

    if (isReal) scheduleTextureGuard();
    return true;
  };

  const REQUIRED_TEXTURED = new Set([
    'AvatarBody',
    'AvatarHead',
    'outfit_top',
    'outfit_bottom',
    'outfit_shoes',
    'AvatarTeethLower',
    'AvatarTeethUpper',
    'AvatarEyelashes',
  ]);

  const checkTextures = () => {
    const vrm = window.__animatAvatar?.vrm;
    if (!vrm?.scene) return;
    const missing = [];
    vrm.scene.traverse((o) => {
      if (!o.isMesh || !o.material) return;
      for (const m of (Array.isArray(o.material) ? o.material : [o.material])) {
        if (!m?.name || !REQUIRED_TEXTURED.has(m.name)) continue;
        if (!m.map) missing.push(m.name);
      }
    });
    if (!missing.length) {
      try { sessionStorage.removeItem('animat.textureRetry'); } catch {}
      return;
    }
    let retried = false;
    try { retried = sessionStorage.getItem('animat.textureRetry') === '1'; } catch {}
    if (retried) {
      console.warn('[avatar-look] textures still missing after retry:', missing);
      return;
    }
    try { sessionStorage.setItem('animat.textureRetry', '1'); } catch {}
    const url = new URL(location.href);
    url.searchParams.set('retryTexture', String(Date.now()));
    console.warn('[avatar-look] textures missing, reloading once:', missing);
    location.replace(url.toString());
  };

  let textureGuardTimer = null;
  function scheduleTextureGuard() {
    if (textureGuardTimer) return;
    textureGuardTimer = setTimeout(checkTextures, 2200);
  }

  // Kept for the local verification harness; safe no-op for normal visitors.
  window.__nlbCheckTextures = checkTextures;

  const boot = () => {
    if (apply()) return;
    const timer = setInterval(() => {
      if (apply()) clearInterval(timer);
    }, 120);
    setTimeout(() => clearInterval(timer), 20000);
  };
  if (document.body.dataset.avatar === 'ready') boot();
  else {
    const obs = new MutationObserver(() => {
      if (document.body.dataset.avatar === 'ready') { obs.disconnect(); boot(); }
    });
    obs.observe(document.body, { attributes: true, attributeFilter: ['data-avatar'] });
    boot();
  }
})();