/**
 * Velaris WebGL Animated Background (adapted for Vanilla JS / FastAPI static serving)
 * Deep-navy enterprise fluid shader with graceful CSS fallback & reduced-motion support.
 */
(function (global) {
  "use strict";

  const VERTEX_SRC = `
    attribute vec2 a_position;
    varying vec2 v_uv;
    void main() {
      v_uv = a_position * 0.5 + 0.5;
      gl_Position = vec4(a_position, 0.0, 1.0);
    }
  `;

  const FRAGMENT_SRC = `
    precision mediump float;
    varying vec2 v_uv;
    uniform float u_time;
    uniform vec2 u_resolution;
    uniform vec3 u_bg;
    uniform vec3 u_c1;
    uniform vec3 u_c2;
    uniform vec3 u_c3;
    uniform vec3 u_c4;

    float hash(vec2 p) {
      return fract(sin(dot(p, vec2(127.1, 311.7))) * 43758.5453123);
    }

    float noise(vec2 p) {
      vec2 i = floor(p);
      vec2 f = fract(p);
      vec2 u = f * f * (3.0 - 2.0 * f);
      return mix(
        mix(hash(i + vec2(0.0, 0.0)), hash(i + vec2(1.0, 0.0)), u.x),
        mix(hash(i + vec2(0.0, 1.0)), hash(i + vec2(1.0, 1.0)), u.x),
        u.y
      );
    }

    float fbm(vec2 p) {
      float v = 0.0;
      float a = 0.5;
      mat2 rot = mat2(0.8, 0.6, -0.6, 0.8);
      for (int i = 0; i < 4; i++) {
        v += a * noise(p);
        p = rot * p * 2.02;
        a *= 0.5;
      }
      return v;
    }

    void main() {
      vec2 aspect = vec2(u_resolution.x / max(u_resolution.y, 1.0), 1.0);
      vec2 uv = (v_uv - 0.5) * aspect * 1.4;
      float t = u_time * 0.045;

      vec2 q = vec2(fbm(uv + vec2(0.0, t)), fbm(uv + vec2(5.2, -t * 0.7)));
      vec2 r = vec2(fbm(uv + 2.2 * q + vec2(1.7, 9.2) + t * 0.4), fbm(uv + 2.2 * q + vec2(8.3, 2.8) - t * 0.3));
      float f = fbm(uv + 1.8 * r);

      vec3 col = mix(u_bg, u_c4, smoothstep(0.18, 0.60, f));
      col = mix(col, u_c1, smoothstep(0.40, 0.82, f) * 0.35);
      col = mix(col, u_c2, smoothstep(0.58, 0.94, length(q)) * 0.22);
      col = mix(col, u_c3, smoothstep(0.72, 1.0, r.x) * 0.16);

      // Deep navy vignette so header text and controls stay crisp
      float vig = smoothstep(1.25, 0.2, length(v_uv - 0.5));
      col = mix(u_bg, col, 0.30 + 0.45 * vig);

      gl_FragColor = vec4(col, 1.0);
    }
  `;

  function hexToRgbNorm(hex) {
    const clean = hex.replace("#", "");
    const num = parseInt(clean, 16);
    return [((num >> 16) & 255) / 255, ((num >> 8) & 255) / 255, (num & 255) / 255];
  }

  function compileShader(gl, type, source) {
    const shader = gl.createShader(type);
    if (!shader) return null;
    gl.shaderSource(shader, source);
    gl.compileShader(shader);
    if (!gl.getShaderParameter(shader, gl.COMPILE_STATUS)) {
      console.warn("[Velaris] Shader compile error:", gl.getShaderInfoLog(shader));
      gl.deleteShader(shader);
      return null;
    }
    return shader;
  }

  function mountVelaris(container, options = {}) {
    if (!container) return { destroy() {}, fallback: true };

    const colors = {
      bg: options.bg || "#050B18",
      c1: options.c1 || "#1D4ED8",
      c2: options.c2 || "#2563EB",
      c3: options.c3 || "#0EA5E9",
      c4: options.c4 || "#172554",
    };

    const applyFallback = () => {
      container.style.background = `radial-gradient(ellipse at 20% 20%, ${colors.c1}44 0%, transparent 55%), radial-gradient(ellipse at 85% 30%, ${colors.c3}33 0%, transparent 50%), linear-gradient(135deg, ${colors.bg} 0%, ${colors.c4} 100%)`;
    };

    const canvas = document.createElement("canvas");
    canvas.setAttribute("aria-hidden", "true");
    canvas.style.cssText = "position:absolute;inset:0;width:100%;height:100%;display:block;pointer-events:none;z-index:0;";
    container.prepend(canvas);

    const gl = canvas.getContext("webgl", { alpha: false, antialias: false, powerPreference: "low-power" });
    if (!gl) {
      canvas.remove();
      applyFallback();
      return { destroy() {}, fallback: true };
    }

    const vs = compileShader(gl, gl.VERTEX_SHADER, VERTEX_SRC);
    const fs = compileShader(gl, gl.FRAGMENT_SHADER, FRAGMENT_SRC);
    if (!vs || !fs) {
      if (vs) gl.deleteShader(vs);
      if (fs) gl.deleteShader(fs);
      canvas.remove();
      applyFallback();
      return { destroy() {}, fallback: true };
    }

    const program = gl.createProgram();
    gl.attachShader(program, vs);
    gl.attachShader(program, fs);
    gl.linkProgram(program);

    if (!gl.getProgramParameter(program, gl.LINK_STATUS)) {
      console.warn("[Velaris] Program link error:", gl.getProgramInfoLog(program));
      gl.deleteProgram(program);
      gl.deleteShader(vs);
      gl.deleteShader(fs);
      canvas.remove();
      applyFallback();
      return { destroy() {}, fallback: true };
    }

    const buffer = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, buffer);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([-1, -1, 1, -1, -1, 1, -1, 1, 1, -1, 1, 1]), gl.STATIC_DRAW);

    const posLoc = gl.getAttribLocation(program, "a_position");
    gl.enableVertexAttribArray(posLoc);
    gl.vertexAttribPointer(posLoc, 2, gl.FLOAT, false, 0, 0);

    gl.useProgram(program);
    const uTime = gl.getUniformLocation(program, "u_time");
    const uRes = gl.getUniformLocation(program, "u_resolution");
    gl.uniform3fv(gl.getUniformLocation(program, "u_bg"), hexToRgbNorm(colors.bg));
    gl.uniform3fv(gl.getUniformLocation(program, "u_c1"), hexToRgbNorm(colors.c1));
    gl.uniform3fv(gl.getUniformLocation(program, "u_c2"), hexToRgbNorm(colors.c2));
    gl.uniform3fv(gl.getUniformLocation(program, "u_c3"), hexToRgbNorm(colors.c3));
    gl.uniform3fv(gl.getUniformLocation(program, "u_c4"), hexToRgbNorm(colors.c4));

    const resize = () => {
      const dpr = Math.min(window.devicePixelRatio || 1, 2);
      const w = Math.max(1, Math.floor(container.clientWidth * dpr));
      const h = Math.max(1, Math.floor(container.clientHeight * dpr));
      if (canvas.width !== w || canvas.height !== h) {
        canvas.width = w;
        canvas.height = h;
      }
      gl.viewport(0, 0, w, h);
      gl.uniform2f(uRes, w, h);
    };

    resize();
    let ro = null;
    if (typeof ResizeObserver !== "undefined") {
      ro = new ResizeObserver(resize);
      ro.observe(container);
    } else {
      window.addEventListener("resize", resize);
    }

    const reducedMotion = window.matchMedia && window.matchMedia("(prefers-reduced-motion: reduce)").matches;
    let rafId = null;
    const startMs = performance.now();

    const drawFrame = (nowMs) => {
      gl.uniform1f(uTime, (nowMs - startMs) / 1000.0);
      gl.drawArrays(gl.TRIANGLES, 0, 6);
      if (!reducedMotion) {
        rafId = requestAnimationFrame(drawFrame);
      }
    };

    drawFrame(startMs);

    return {
      fallback: false,
      destroy() {
        if (rafId !== null) cancelAnimationFrame(rafId);
        if (ro) ro.disconnect();
        else window.removeEventListener("resize", resize);
        gl.deleteBuffer(buffer);
        gl.deleteProgram(program);
        gl.deleteShader(vs);
        gl.deleteShader(fs);
        canvas.remove();
      },
    };
  }

  global.mountVelaris = mountVelaris;
})(window);

