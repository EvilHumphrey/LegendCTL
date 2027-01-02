import * as THREE from './vendor/three.module.min.js';
import { pad, studio } from './pad.js';

// Camera position, then the point it looks at.
const VIEWS = {
  home: [0, -1.1, 7.5, 0, .12, 0], right: [.5, -1.5, 4, .1, .32, .1], left: [-.7, -1, 4, -.5, .62, .1],
  trig: [.5, 2.9, 4.6, 0, .95, -.2], btn: [.95, -.7, 3.5, .7, .55, .1], light: [-2.5, -2.3, 5.6, 0, .05, 0],
  rum: [0, -3.1, 5.2, 0, -.25, 0], conn: [.7, .75, 3.6, .05, 1.3, -.1],
};
const calm = matchMedia('(prefers-reduced-motion: reduce)');

// Draws the controller and moves the camera to whichever part is on screen.
// Returns null where 3D isn't available; the page works without it.
export function createScene(canvas, sticks) {
  let gl;
  try { gl = new THREE.WebGLRenderer({ canvas, antialias: true, alpha: true }); } catch { return null; }
  gl.toneMapping = THREE.ACESFilmicToneMapping;
  gl.toneMappingExposure = .8;
  gl.shadowMap.enabled = true;
  gl.shadowMap.type = THREE.PCFSoftShadowMap;
  const scene = new THREE.Scene(), camera = new THREE.PerspectiveCamera(28, 1, .1, 80);
  let model, strips, room;
  const isDark = () => document.documentElement.dataset.theme === 'dark';
  const paint = () => { if (strips) model.paint(...strips.map(c => c ?? (isDark() ? '#34363b' : '#9a9da4'))); }; // null is a light that's off.
  const build = () => {
    if (model) {
      scene.remove(model.G);
      model.G.traverse(o => { o.dispose?.(); o.geometry?.dispose(); for (const m of [o.material].flat()) { m?.map?.dispose(); m?.dispose(); } });
    }
    model = pad(isDark());
    if (!room?.isTexture) { // Just after an update pad.js can still be version 8's. What its studio() leaves behind can't be cleaned up, so that one is kept.
      room?.dispose();
      room = studio(gl, isDark());
    }
    scene.environment = room.texture ?? room;
    scene.add(model.G);
    paint();
  };
  build();
  const light = new THREE.DirectionalLight(0xffffff, 1.5);
  light.position.set(-2, 4, 6);
  light.castShadow = true;
  light.shadow.mapSize.set(2048, 2048);
  light.shadow.radius = 6;
  light.shadow.bias = -.001;
  Object.assign(light.shadow.camera, { left: -3, right: 3, top: 3, bottom: -3 });
  scene.add(light);

  let at = [...VIEWS.home], to = at, dirty = true, held = [0, 0, 0, 0];
  const resize = () => {
    const { clientWidth: w, clientHeight: h } = canvas.parentElement;
    if (!w || !h) return;
    gl.setPixelRatio(Math.min(devicePixelRatio, 2));
    gl.setSize(w, h);
    camera.aspect = w / h;
    // Leave room for the title: beside the controller, or under it in a narrow window.
    camera.setViewOffset(w, h, w > 620 ? -w * .15 : 0, w > 620 ? 0 : h * .1, w, h);
    dirty = true;
  };
  addEventListener('legendctl-theme', () => { build(); held = [0, 0, 0, 0]; dirty = true; });
  new ResizeObserver(resize).observe(canvas.parentElement);
  resize();

  const frame = () => {
    requestAnimationFrame(frame);
    at = at.map((v, i) => {
      const d = to[i] - v;
      if (Math.abs(d) < .002) return to[i];
      dirty = true;
      return calm.matches ? to[i] : v + d * .13;
    });
    const now = sticks();
    if (now.some((v, i) => Math.abs(v - held[i]) > .004)) {
      held = now;
      model.P.leftTilt.rotation.set(now[1] * .42, now[0] * .42, 0);
      model.P.rightTilt.rotation.set(now[3] * .42, now[2] * .42, 0);
      dirty = true;
    }
    if (!dirty) return;
    dirty = false;
    camera.position.set(at[0], at[1], at[2]);
    camera.lookAt(at[3], at[4], at[5]);
    gl.render(scene, camera);
  };
  frame();
  return {
    look(view) { to = VIEWS[view]; },
    paint(left, right) { strips = [left, right]; paint(); dirty = true; },
  };
}
