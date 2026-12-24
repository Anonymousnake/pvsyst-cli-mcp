"""Zero-CDN inline WebGL2 GPU instanced 3D renderer for standalone & MCP App HTML previews.

Renders 10,000+ PV tables / articulated tracker segments, 3D DEM TIN surfaces (elevation & slope),
site boundaries, exclusion zones, 3D obstacles, and real-time solar projected shadows in GPU
hardware via WebGL2 instanced drawing (`drawArraysInstanced`), with automatic seamless fallback
to the existing Canvas 2D renderer when WebGL2 is unavailable.
"""
from __future__ import annotations

WEBGL2_RENDERER_JS = r"""
function createWebGL2Renderer(canvas, sc, bounds) {
  const gl = canvas.getContext('webgl2', { antialias: true, alpha: false, preserveDrawingBuffer: false });
  if (!gl) return null;

  function compile(type, src) {
    const sh = gl.createShader(type);
    gl.shaderSource(sh, src);
    gl.compileShader(sh);
    if (!gl.getShaderParameter(sh, gl.COMPILE_STATUS)) {
      gl.deleteShader(sh);
      return null;
    }
    return sh;
  }
  function link(vsSrc, fsSrc) {
    const vs = compile(gl.VERTEX_SHADER, vsSrc);
    const fs = compile(gl.FRAGMENT_SHADER, fsSrc);
    if (!vs || !fs) return null;
    const p = gl.createProgram();
    gl.attachShader(p, vs);
    gl.attachShader(p, fs);
    gl.linkProgram(p);
    gl.deleteShader(vs);
    gl.deleteShader(fs);
    if (!gl.getProgramParameter(p, gl.LINK_STATUS)) {
      gl.deleteProgram(p);
      return null;
    }
    return p;
  }

  // Shared orthographic orbit-camera projection matching Canvas 2D exactly
  const CAM_GLSL = `
    uniform vec3 uCenter;
    uniform vec4 uCam;    // yaw, pitch, scaleX, scaleY
    uniform vec2 uPanNdc; // panX_ndc, panY_ndc
    uniform float uSpan;
    vec4 projectWorld(vec3 wp, float depthBias) {
      vec3 d = wp - uCenter;
      float cyw = cos(uCam.x), syw = sin(uCam.x);
      float cp = cos(uCam.y), sp = sin(uCam.y);
      float rx = d.x * cyw - d.y * syw;
      float ry0 = d.x * syw + d.y * cyw;
      float ry = ry0 * cp + d.z * sp;
      float rz = -ry0 * sp + d.z * cp;
      float nx = uPanNdc.x + rx * uCam.z;
      float ny = uPanNdc.y + rz * uCam.w;
      float nz = clamp(-ry / (uSpan * 3.0) + depthBias, -0.995, 0.995);
      return vec4(nx, ny, nz, 1.0);
    }
  `;

  // 1. General shaded mesh program (DEM TIN + 3D obstacles + boundary lines)
  const progMesh = link(
    `#version 300 es
    precision highp float;
    layout(location=0) in vec3 aPos;
    layout(location=1) in vec3 aNorm;
    layout(location=2) in vec4 aCol;
    layout(location=3) in vec4 aColAlt;
    uniform float uUseAlt;
    uniform vec3 uSunDir;
    uniform float uLit;
    uniform float uDepthBias;
    ${CAM_GLSL}
    out vec4 vCol;
    void main() {
      vec4 base = mix(aCol, aColAlt, uUseAlt);
      float ndl = max(0.0, dot(normalize(aNorm), normalize(uSunDir)));
      float shade = mix(1.0, 0.48 + 0.52 * ndl, uLit);
      vCol = vec4(base.rgb * shade, base.a);
      gl_Position = projectWorld(aPos, uDepthBias);
    }`,
    `#version 300 es
    precision highp float;
    in vec4 vCol;
    out vec4 outCol;
    void main() { outCol = vCol; }`
  );

  // 2. Instanced PV table & GPU projected shadow program (10,000+ tables in ONE draw call!)
  const progTable = link(
    `#version 300 es
    precision highp float;
    layout(location=0) in vec2 aUv;
    layout(location=1) in vec3 aC0;
    layout(location=2) in vec3 aC1;
    layout(location=3) in vec3 aC2;
    layout(location=4) in vec3 aC3;
    layout(location=5) in float aKind;
    layout(location=6) in float aShade;
    layout(location=7) in float aGroup;
    layout(location=8) in float aGrade;
    layout(location=9) in vec2 aMembership;
    uniform vec3 uSunDir;
    uniform float uShadowMode;
    uniform float uBaseZ;
    uniform float uTableColorMode;
    ${CAM_GLSL}
    out vec4 vCol;
    out vec2 vUv;
    vec3 gradingHeatmapRgb(float dz) {
      if (dz > 0.02) return mix(vec3(0.95, 0.65, 0.45), vec3(0.86, 0.12, 0.18), clamp(dz / 1.0, 0.0, 1.0));
      if (dz < -0.02) return mix(vec3(0.45, 0.72, 0.96), vec3(0.10, 0.28, 0.88), clamp(-dz / 1.0, 0.0, 1.0));
      return vec3(0.45, 0.58, 0.56);
    }
    vec3 shadeHeatmapRgb(float pct) {
      float t = clamp(pct / 35.0, 0.0, 1.0);
      if (t < 0.33) return mix(vec3(0.06, 0.72, 0.50), vec3(0.92, 0.82, 0.14), t / 0.33);
      if (t < 0.66) return mix(vec3(0.92, 0.82, 0.14), vec3(0.96, 0.45, 0.09), (t - 0.33) / 0.33);
      return mix(vec3(0.96, 0.45, 0.09), vec3(0.86, 0.12, 0.22), (t - 0.66) / 0.34);
    }
    vec3 mpptPaletteRgb(float grp) {
      int g = int(mod(max(0.0, floor(grp + 0.5)), 12.0));
      if (g == 0) return vec3(0.05, 0.65, 0.91);
      if (g == 1) return vec3(0.06, 0.72, 0.50);
      if (g == 2) return vec3(0.96, 0.62, 0.04);
      if (g == 3) return vec3(0.94, 0.27, 0.27);
      if (g == 4) return vec3(0.66, 0.33, 0.97);
      if (g == 5) return vec3(0.93, 0.28, 0.60);
      if (g == 6) return vec3(0.08, 0.72, 0.65);
      if (g == 7) return vec3(0.98, 0.45, 0.09);
      if (g == 8) return vec3(0.52, 0.80, 0.09);
      if (g == 9) return vec3(0.39, 0.40, 0.95);
      if (g == 10) return vec3(0.92, 0.70, 0.03);
      return vec3(0.02, 0.71, 0.83);
    }
    void main() {
      vec3 wp = mix(mix(aC0, aC1, aUv.x), mix(aC3, aC2, aUv.x), aUv.y);
      vUv = aUv;
      if (uShadowMode > 0.5) {
        float k = min(8.0, 1.0 / max(0.08, uSunDir.z));
        float dz = max(0.0, wp.z - uBaseZ);
        vec3 sp = vec3(wp.x - uSunDir.x * dz * k, wp.y - uSunDir.y * dz * k, uBaseZ + 0.03);
        vCol = vec4(0.01, 0.03, 0.09, 0.44);
        gl_Position = projectWorld(sp, 0.0);
      } else {
        vec3 n = normalize(cross(aC1 - aC0, aC3 - aC0));
        if (n.z < 0.0) n = -n;
        float ndl = max(0.0, dot(n, normalize(uSunDir)));
        vec3 base = (aKind > 0.5) ? vec3(0.06, 0.46, 0.88) : vec3(0.11, 0.30, 0.85);
        if (aMembership.y > 0.5) {
          base = vec3(.94,.27,.27);
        } else if (uTableColorMode > 3.5) {
          if (aMembership.x > 0.) base = mpptPaletteRgb(mod(aMembership.x-1.,6.));
        } else if (uTableColorMode > 2.5 && aGrade > -900.0) {
          base = gradingHeatmapRgb(aGrade);
        } else if (uTableColorMode > 1.5 && aGroup >= 0.0) {
          base = mpptPaletteRgb(aGroup);
        } else if (uTableColorMode > 0.5 && aShade >= 0.0) {
          base = shadeHeatmapRgb(aShade);
        }
        float lit = 0.52 + 0.48 * ndl;
        vCol = vec4(base * lit, 0.94);
        gl_Position = projectWorld(wp, 0.0);
      }
    }`,
    `#version 300 es
    precision highp float;
    in vec4 vCol;
    in vec2 vUv;
    uniform float uShadowMode;
    out vec4 outCol;
    void main() {
      if (uShadowMode < 0.5) {
        float edge = min(min(vUv.x, 1.0 - vUv.x), min(vUv.y, 1.0 - vUv.y));
        if (edge < 0.035) {
          outCol = vec4(0.58, 0.77, 0.99, 0.95);
          return;
        }
      }
      outCol = vCol;
    }`
  );

  if (!progMesh || !progTable) return null;

  function rampRgb(t) {
    const c = Math.max(0, Math.min(1, t));
    return [(30 + 215 * c) / 255, (110 + 110 * (1 - Math.abs(c - 0.5) * 2)) / 255, (190 * (1 - c)) / 255];
  }

  function makeMeshVao(data) {
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    const vbo = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(data), gl.STATIC_DRAW);
    const stride = 14 * 4;
    gl.enableVertexAttribArray(0); gl.vertexAttribPointer(0, 3, gl.FLOAT, false, stride, 0);
    gl.enableVertexAttribArray(1); gl.vertexAttribPointer(1, 3, gl.FLOAT, false, stride, 12);
    gl.enableVertexAttribArray(2); gl.vertexAttribPointer(2, 4, gl.FLOAT, false, stride, 24);
    gl.enableVertexAttribArray(3); gl.vertexAttribPointer(3, 4, gl.FLOAT, false, stride, 40);
    gl.bindVertexArray(null);
    return { vao, count: Math.floor(data.length / 14) };
  }

  // Build DEM TIN static buffer
  const tinData = [];
  const z0 = (sc.elev_range && sc.elev_range[0]) || 0;
  const dz = Math.max(0.1, ((sc.elev_range && sc.elev_range[1]) || z0 + 1) - z0);
  (sc.terrain_tris || []).forEach((tri, idx) => {
    const p0 = sc.terrain_verts[tri[0]], p1 = sc.terrain_verts[tri[1]], p2 = sc.terrain_verts[tri[2]];
    if (!p0 || !p1 || !p2) return;
    const ux = p1[0] - p0[0], uy = p1[1] - p0[1], uz = p1[2] - p0[2];
    const vx = p2[0] - p0[0], vy = p2[1] - p0[1], vz = p2[2] - p0[2];
    let nx = uy * vz - uz * vy, ny = uz * vx - ux * vz, nz = ux * vy - uy * vx;
    if (nz < 0) { nx = -nx; ny = -ny; nz = -nz; }
    const zAvg = (p0[2] + p1[2] + p2[2]) / 3;
    const ce = rampRgb((zAvg - z0) / dz);
    const cs = rampRgb(((sc.terrain_slopes && sc.terrain_slopes[idx]) || 0) / 25.0);
    [p0, p1, p2].forEach(p => {
      tinData.push(p[0], p[1], p[2], nx, ny, nz, ce[0], ce[1], ce[2], 0.92, cs[0], cs[1], cs[2], 0.92);
    });
  });
  const tinMesh = makeMeshVao(tinData);

  // Build 3D obstacles box static buffer + obstacle top quads for GPU shadow projection
  const obsData = [];
  const obsTopQuads = [];
  [...(sc.obstacles || []), ...(sc.roof_meshes || [])].forEach(o => (o.triangles || []).forEach(tri => {
    const [a,b,c] = tri.map(index => o.vertices[index]);
    const u=b.map((v,i)=>v-a[i]), v=c.map((x,i)=>x-a[i]);
    const normal=[u[1]*v[2]-u[2]*v[1],u[2]*v[0]-u[0]*v[2],u[0]*v[1]-u[1]*v[0]];
    const color=[0.45,0.52,0.62,0.95];
    [a,b,c].forEach(p=>obsData.push(...p,...normal,...color,...color));
    obsTopQuads.push([a,b,c,c]);
  }));
  const obsMesh = makeMeshVao(obsData);

  // 2D ear-clipping triangulation for arbitrary simple (convex or concave U/L-shaped) polygons
  function earClipTriangulate(pts) {
    const rawN = pts ? pts.length : 0;
    if (rawN < 3) return [];
    const ring = [];
    for (let i = 0; i < rawN; i++) {
      const p = pts[i];
      if (ring.length) {
        const prev = pts[ring[ring.length - 1]];
        if (Math.hypot(p[0] - prev[0], p[1] - prev[1]) <= 1e-7) continue;
      }
      ring.push(i);
    }
    while (ring.length > 2) {
      const first = pts[ring[0]], last = pts[ring[ring.length - 1]];
      if (Math.hypot(first[0] - last[0], first[1] - last[1]) <= 1e-7) ring.pop();
      else break;
    }
    const n = ring.length;
    if (n < 3) return [];
    if (n === 3) return [[ring[0], ring[1], ring[2]]];
    let area2 = 0;
    for (let i = 0; i < n; i++) {
      const a = pts[ring[i]], b = pts[ring[(i + 1) % n]];
      area2 += a[0] * b[1] - b[0] * a[1];
    }
    const idx = [];
    for (let i = 0; i < n; i++) idx.push(area2 >= 0 ? ring[i] : ring[n - 1 - i]);
    function cross2(a, b, c) { return (b[0] - a[0]) * (c[1] - a[1]) - (b[1] - a[1]) * (c[0] - a[0]); }
    function inTri(p, a, b, c) {
      return cross2(a, b, p) >= -1e-9 && cross2(b, c, p) >= -1e-9 && cross2(c, a, p) >= -1e-9;
    }
    const tris = [];
    let guard = n * n + 10;
    while (idx.length > 3 && guard-- > 0) {
      let clipped = false;
      const m = idx.length;
      for (let pass = 0; pass < 2 && !clipped; pass++) {
        const minCross = pass === 0 ? 1e-9 : -1e-9;
        for (let i = 0; i < m; i++) {
          const ia = idx[(i + m - 1) % m], ib = idx[i], ic = idx[(i + 1) % m];
          const a = pts[ia], b = pts[ib], c = pts[ic];
          const cr = cross2(a, b, c);
          if (cr <= minCross) continue;
          let hasInside = false;
          for (let j = 0; j < m; j++) {
            const ij = idx[j];
            if (ij === ia || ij === ib || ij === ic) continue;
            if (inTri(pts[ij], a, b, c)) { hasInside = true; break; }
          }
          if (!hasInside) {
            if (cr > 1e-12) tris.push([ia, ib, ic]);
            idx.splice(i, 1);
            clipped = true;
            break;
          }
        }
      }
      if (!clipped) break;
    }
    if (idx.length === 3) tris.push([idx[0], idx[1], idx[2]]);
    return tris;
  }

  // Fast startup-only DEM TIN elevation lookup so buried tables below raised terraces never cast phantom shadows
  const tinBounds = (sc.terrain_tris || []).map(tri => {
    const p0 = sc.terrain_verts[tri[0]], p1 = sc.terrain_verts[tri[1]], p2 = sc.terrain_verts[tri[2]];
    if (!p0 || !p1 || !p2) return null;
    const denom = (p1[1] - p2[1]) * (p0[0] - p2[0]) + (p2[0] - p1[0]) * (p0[1] - p2[1]);
    return {
      p0, p1, p2, denom,
      minX: Math.min(p0[0], p1[0], p2[0]), maxX: Math.max(p0[0], p1[0], p2[0]),
      minY: Math.min(p0[1], p1[1], p2[1]), maxY: Math.max(p0[1], p1[1], p2[1]),
    };
  }).filter(Boolean);

  function sampleTerrainZ(x, y) {
    for (let i = 0; i < tinBounds.length; i++) {
      const t = tinBounds[i];
      if (x < t.minX - 1e-4 || x > t.maxX + 1e-4 || y < t.minY - 1e-4 || y > t.maxY + 1e-4 || Math.abs(t.denom) <= 1e-12) continue;
      const w1 = ((t.p1[1] - t.p2[1]) * (x - t.p2[0]) + (t.p2[0] - t.p1[0]) * (y - t.p2[1])) / t.denom;
      const w2 = ((t.p2[1] - t.p0[1]) * (x - t.p2[0]) + (t.p0[0] - t.p2[0]) * (y - t.p2[1])) / t.denom;
      const w3 = 1.0 - w1 - w2;
      if (w1 >= -1e-4 && w2 >= -1e-4 && w3 >= -1e-4) return w1 * t.p0[2] + w2 * t.p1[2] + w3 * t.p2[2];
    }
    return null;
  }

  function isBuriedBelowTerrain(cs) {
    if (!tinBounds.length || !cs || !cs.length) return false;
    let checked = 0;
    for (let i = 0; i < cs.length; i++) {
      const p = cs[i];
      const gz = sampleTerrainZ(p[0], p[1]);
      if (gz === null || p[2] >= gz - 0.05) return false;
      checked++;
    }
    return checked > 0;
  }

  // Build site polygon & exclusion zone boundary lines + ear-clipped exclusion fill polygons
  const lineData = [];
  const exclFillData = [];
  function pushPolyLines(pts, zVal, r, g, b) {
    if (!pts || pts.length < 2) return;
    for (let i = 0; i < pts.length; i++) {
      const a = pts[i], c = pts[(i + 1) % pts.length];
      lineData.push(a[0], a[1], zVal, 0, 0, 1, r, g, b, 1, r, g, b, 1);
      lineData.push(c[0], c[1], zVal, 0, 0, 1, r, g, b, 1, r, g, b, 1);
    }
  }
  pushPolyLines(sc.site_polygon, z0 + 0.08, 0.13, 0.77, 0.37);
  (sc.exclusion_zones || []).forEach(ex => {
    pushPolyLines(ex, z0 + 0.12, 0.94, 0.27, 0.27);
    earClipTriangulate(ex).forEach(([ia, ib, ic]) => {
      [ex[ia], ex[ib], ex[ic]].forEach(p => {
        exclFillData.push(p[0], p[1], z0 + 0.10, 0, 0, 1, 0.94, 0.27, 0.27, 0.28, 0.94, 0.27, 0.27, 0.28);
      });
    });
  });
  (sc.mv_routes || []).forEach(rt => {
    const pts = rt.points || [];
    for (let i = 0; i + 1 < pts.length; i++) {
      const a = pts[i], b = pts[i + 1];
      const za = (a[2] !== undefined ? a[2] : z0) + 0.35, zb = (b[2] !== undefined ? b[2] : z0) + 0.35;
      lineData.push(a[0], a[1], za, 0, 0, 1, 0.98, 0.48, 0.08, 1, 0.98, 0.48, 0.08, 1);
      lineData.push(b[0], b[1], zb, 0, 0, 1, 0.98, 0.48, 0.08, 1, 0.98, 0.48, 0.08, 1);
    }
  });
  (sc.mv_transformers || []).forEach(tx => {
    const tz = (tx.z !== undefined ? tx.z : z0) + 0.4;
    pushPolyLines([[tx.x - 2.0, tx.y - 1.5], [tx.x + 2.0, tx.y - 1.5], [tx.x + 2.0, tx.y + 1.5], [tx.x - 2.0, tx.y + 1.5]], tz, 0.98, 0.82, 0.08);
  });
  (sc.civil_roads || []).forEach(rd => {
    const pts = rd.points || [];
    for (let i = 0; i + 1 < pts.length; i++) {
      const a = pts[i], b = pts[i + 1];
      const za = (a[2] !== undefined ? a[2] : z0) + 0.22, zb = (b[2] !== undefined ? b[2] : z0) + 0.22;
      lineData.push(a[0], a[1], za, 0, 0, 1, 0.75, 0.78, 0.82, 1, 0.75, 0.78, 0.82, 1);
      lineData.push(b[0], b[1], zb, 0, 0, 1, 0.75, 0.78, 0.82, 1, 0.75, 0.78, 0.82, 1);
    }
  });
  if (sc.civil_fence && sc.civil_fence.length >= 3) pushPolyLines(sc.civil_fence, z0 + 0.25, 0.96, 0.72, 0.14);
  const lineMesh = makeMeshVao(lineData);
  const exclFillMesh = makeMeshVao(exclFillData);

  // Build instanced PV buffer: use Rust pre-packed Float32 buffers when provided (O(1) load for 10,000+ tables!),
  // falling back to JS ear-clipping + DEM burial loop identically when absent.
  const tblList = sc.tables || [];
  const INST_FLOATS = 16;
  function decodeF32B64(b64) {
    if (!b64) return new Float32Array(0);
    const bin = atob(b64);
    const u8 = new Uint8Array(bin.length);
    for (let i = 0; i < bin.length; i++) u8[i] = bin.charCodeAt(i);
    return new Float32Array(u8.buffer);
  }
  let instCount = 0;
  let shdQuadCount = 0;
  let instData;
  let shdQuadData;
  let extraShdArr;
  let extraShdCount = 0;
  const membership = [];
  const needsMembership = tblList.some(t=>t.has_contact || t.verified);
  if (!needsMembership && sc.webgl_packed && typeof sc.webgl_packed.inst_b64 === 'string') {
    instData = decodeF32B64(sc.webgl_packed.inst_b64);
    shdQuadData = decodeF32B64(sc.webgl_packed.shd_quad_b64);
    const preExtra = decodeF32B64(sc.webgl_packed.extra_shd_b64);
    instCount = Math.floor(instData.length / INST_FLOATS);
    shdQuadCount = Math.floor(shdQuadData.length / INST_FLOATS);
    const preExtraCnt = Math.floor(preExtra.length / INST_FLOATS);
    extraShdCount = preExtraCnt + obsTopQuads.length;
    extraShdArr = new Float32Array(extraShdCount * INST_FLOATS);
    if (preExtra.length) extraShdArr.set(preExtra, 0);
    obsTopQuads.forEach((q, idx) => {
      const off = (preExtraCnt + idx) * INST_FLOATS;
      for (let k = 0; k < 4; k++) {
        extraShdArr[off + k * 3] = q[k][0];
        extraShdArr[off + k * 3 + 1] = q[k][1];
        extraShdArr[off + k * 3 + 2] = q[k][2];
      }
    });
  } else {
    const instRaw = [];
    const shdQuadRaw = [];
    const extraShadowQuads = [...obsTopQuads];
    function pushQuadInst(arr, c0, c1, c2, c3, isTrk, shdPct, mpptGrp, grM) {
      arr.push(c0[0], c0[1], c0[2], c1[0], c1[1], c1[2], c2[0], c2[1], c2[2], c3[0], c3[1], c3[2], isTrk, shdPct, mpptGrp, grM);
    }
    for (let i = 0; i < tblList.length; i++) {
      const t = tblList[i], cs = t.corners;
      if (!cs || cs.length < 3) continue;
      const isTrk = tblList[i].tracker ? 1.0 : 0.0;
      const shdPct = (typeof tblList[i].shade === 'number') ? tblList[i].shade : -1.0;
      const mpptGrp = (typeof tblList[i].group === 'number') ? tblList[i].group : -1.0;
      const grM = (typeof tblList[i].grading_m === 'number') ? tblList[i].grading_m : -999.0;
      const buried = isBuriedBelowTerrain(cs);
      const addMembership=()=>{ if (needsMembership) membership.push(t.verified && Array.isArray(t.string_ids) && t.string_ids.length ? t.string_ids[0]+1 : 0, t.has_contact ? 1 : 0); };
      if (cs.length === 4) {
        addMembership();
        pushQuadInst(instRaw, cs[0], cs[1], cs[2], cs[3], isTrk, shdPct, mpptGrp, grM);
        if (!buried) pushQuadInst(shdQuadRaw, cs[0], cs[1], cs[2], cs[3], isTrk, shdPct, mpptGrp, grM);
      } else {
        earClipTriangulate(cs).forEach(([ia, ib, ic]) => {
          const p0 = cs[ia], p1 = cs[ib], p2 = cs[ic];
          addMembership();
          pushQuadInst(instRaw, p0, p1, p2, p2, isTrk, shdPct, mpptGrp, grM);
          if (!buried) extraShadowQuads.push([p0, p1, p2, p2]);
        });
      }
    }
    instCount = instRaw.length / INST_FLOATS;
    shdQuadCount = shdQuadRaw.length / INST_FLOATS;
    instData = new Float32Array(instRaw);
    shdQuadData = new Float32Array(shdQuadRaw);
    extraShdCount = extraShadowQuads.length;
    extraShdArr = new Float32Array(extraShdCount * INST_FLOATS);
    extraShadowQuads.forEach((q, idx) => {
      const off = idx * INST_FLOATS;
      for (let k = 0; k < 4; k++) {
        extraShdArr[off + k * 3] = q[k][0];
        extraShdArr[off + k * 3 + 1] = q[k][1];
        extraShdArr[off + k * 3 + 2] = q[k][2];
      }
    });
  }
  const polyTblMesh = { vao: null, count: 0 };

  function makeInstVao(arr, count) {
    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    const qBuf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, qBuf);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array([0, 0, 1, 0, 1, 1, 0, 0, 1, 1, 0, 1]), gl.STATIC_DRAW);
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 2, gl.FLOAT, false, 0, 0);
    const iBuf = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, iBuf);
    gl.bufferData(gl.ARRAY_BUFFER, arr.subarray(0, count * INST_FLOATS), gl.STATIC_DRAW);
    const iStride = INST_FLOATS * 4;
    for (let loc = 1; loc <= 4; loc++) {
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, 3, gl.FLOAT, false, iStride, (loc - 1) * 12);
      gl.vertexAttribDivisor(loc, 1);
    }
    for (let loc = 5; loc <= 8; loc++) {
      gl.enableVertexAttribArray(loc);
      gl.vertexAttribPointer(loc, 1, gl.FLOAT, false, iStride, 48 + (loc - 5) * 4);
      gl.vertexAttribDivisor(loc, 1);
    }
    gl.bindVertexArray(null);
    return { vao, count };
  }
  const tblInst = makeInstVao(instData, instCount);
  if (needsMembership && membership.length) {
    gl.bindVertexArray(tblInst.vao);
    gl.bindBuffer(gl.ARRAY_BUFFER,gl.createBuffer());
    gl.bufferData(gl.ARRAY_BUFFER,new Float32Array(membership),gl.STATIC_DRAW);
    gl.enableVertexAttribArray(9); gl.vertexAttribPointer(9,2,gl.FLOAT,false,0,0); gl.vertexAttribDivisor(9,1);
    gl.bindVertexArray(null);
  }
  const shdQuadInst = makeInstVao(shdQuadData, shdQuadCount);
  const extraShdInst = makeInstVao(extraShdArr, extraShdCount);

  const uMesh = {
    center: gl.getUniformLocation(progMesh, 'uCenter'),
    cam: gl.getUniformLocation(progMesh, 'uCam'),
    pan: gl.getUniformLocation(progMesh, 'uPanNdc'),
    span: gl.getUniformLocation(progMesh, 'uSpan'),
    alt: gl.getUniformLocation(progMesh, 'uUseAlt'),
    sun: gl.getUniformLocation(progMesh, 'uSunDir'),
    lit: gl.getUniformLocation(progMesh, 'uLit'),
    bias: gl.getUniformLocation(progMesh, 'uDepthBias'),
  };
  const uTbl = {
    center: gl.getUniformLocation(progTable, 'uCenter'),
    cam: gl.getUniformLocation(progTable, 'uCam'),
    pan: gl.getUniformLocation(progTable, 'uPanNdc'),
    span: gl.getUniformLocation(progTable, 'uSpan'),
    sun: gl.getUniformLocation(progTable, 'uSunDir'),
    shd: gl.getUniformLocation(progTable, 'uShadowMode'),
    baseZ: gl.getUniformLocation(progTable, 'uBaseZ'),
    tblColMode: gl.getUniformLocation(progTable, 'uTableColorMode'),
  };

  return {
    name: 'WebGL2 GPU',
    tableCount: instCount,
    render(cam, sun, opts) {
      const t0 = performance.now();
      const W = canvas.width, H = canvas.height;
      gl.viewport(0, 0, W, H);
      gl.clearColor(0.067, 0.094, 0.153, 1.0);
      gl.enable(gl.DEPTH_TEST);
      gl.depthFunc(gl.LEQUAL);
      gl.enable(gl.BLEND);
      gl.blendFunc(gl.SRC_ALPHA, gl.ONE_MINUS_SRC_ALPHA);
      gl.clear(gl.COLOR_BUFFER_BIT | gl.DEPTH_BUFFER_BIT);

      const scf = (Math.min(W, H) * 0.72 * cam.zoom) / bounds.span;
      const scaleX = (2.0 * scf) / W;
      const scaleY = (2.0 * scf) / H;
      const panX = (2.0 * cam.panX) / W;
      const panY = (-2.0 * cam.panY) / H;
      const sunArr = [sun.sx, sun.sy, Math.max(0.08, sun.sz)];

      gl.useProgram(progMesh);
      gl.uniform3f(uMesh.center, bounds.cx, bounds.cy, bounds.cz);
      gl.uniform4f(uMesh.cam, cam.yaw, cam.pitch, scaleX, scaleY);
      gl.uniform2f(uMesh.pan, panX, panY);
      gl.uniform1f(uMesh.span, bounds.span);
      gl.uniform3f(uMesh.sun, sunArr[0], sunArr[1], sunArr[2]);

      // Pass 1: DEM TIN with true hardware depth + tiny polygonOffset (never hides true below-grade burial!)
      if (opts.showTin && tinMesh.count > 0) {
        gl.enable(gl.POLYGON_OFFSET_FILL);
        gl.polygonOffset(1.0, 1.0);
        gl.uniform1f(uMesh.alt, opts.colMode === 'slope' ? 1.0 : 0.0);
        gl.uniform1f(uMesh.lit, 1.0);
        gl.uniform1f(uMesh.bias, 0.0);
        gl.bindVertexArray(tinMesh.vao);
        gl.drawArrays(gl.TRIANGLES, 0, tinMesh.count);
        gl.disable(gl.POLYGON_OFFSET_FILL);
      }

      // Pass 2: Projected shadows (above-ground PV quads + non-quad tables + obstacle tops) & exclusion/site overlays draped cleanly over terrain
      if (opts.showShadows && (shdQuadInst.count > 0 || extraShdInst.count > 0)) {
        gl.disable(gl.DEPTH_TEST);
        gl.depthMask(false);
        gl.useProgram(progTable);
        gl.uniform3f(uTbl.center, bounds.cx, bounds.cy, bounds.cz);
        gl.uniform4f(uTbl.cam, cam.yaw, cam.pitch, scaleX, scaleY);
        gl.uniform2f(uTbl.pan, panX, panY);
        gl.uniform1f(uTbl.span, bounds.span);
        gl.uniform3f(uTbl.sun, sunArr[0], sunArr[1], sunArr[2]);
        gl.uniform1f(uTbl.baseZ, z0);
        gl.uniform1f(uTbl.shd, 1.0);
        if (shdQuadInst.count > 0) {
          gl.bindVertexArray(shdQuadInst.vao);
          gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, shdQuadInst.count);
        }
        if (extraShdInst.count > 0) {
          gl.bindVertexArray(extraShdInst.vao);
          gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, extraShdInst.count);
        }
        gl.depthMask(true);
        gl.enable(gl.DEPTH_TEST);
      }
      if (exclFillMesh.count > 0 || lineMesh.count > 0) {
        gl.disable(gl.DEPTH_TEST);
        gl.depthMask(false);
        gl.useProgram(progMesh);
        gl.uniform1f(uMesh.alt, 0.0);
        gl.uniform1f(uMesh.lit, 0.0);
        gl.uniform1f(uMesh.bias, 0.0);
        if (exclFillMesh.count > 0) {
          gl.bindVertexArray(exclFillMesh.vao);
          gl.drawArrays(gl.TRIANGLES, 0, exclFillMesh.count);
        }
        if (lineMesh.count > 0) {
          gl.bindVertexArray(lineMesh.vao);
          gl.drawArrays(gl.LINES, 0, lineMesh.count);
        }
        gl.depthMask(true);
        gl.enable(gl.DEPTH_TEST);
      }

      // Pass 3: True depth-tested 3D obstacles, non-quad PV footprints, and instanced PV tables (buried tables stay honestly occluded!)
      gl.useProgram(progMesh);
      if (obsMesh.count > 0) {
        gl.uniform1f(uMesh.alt, 0.0);
        gl.uniform1f(uMesh.lit, 1.0);
        gl.uniform1f(uMesh.bias, 0.0);
        gl.bindVertexArray(obsMesh.vao);
        gl.drawArrays(gl.TRIANGLES, 0, obsMesh.count);
      }
      if (polyTblMesh.count > 0) {
        gl.uniform1f(uMesh.alt, 0.0);
        gl.uniform1f(uMesh.lit, 1.0);
        gl.uniform1f(uMesh.bias, 0.0);
        gl.bindVertexArray(polyTblMesh.vao);
        gl.drawArrays(gl.TRIANGLES, 0, polyTblMesh.count);
      }
      if (tblInst.count > 0) {
        gl.useProgram(progTable);
        gl.uniform3f(uTbl.center, bounds.cx, bounds.cy, bounds.cz);
        gl.uniform4f(uTbl.cam, cam.yaw, cam.pitch, scaleX, scaleY);
        gl.uniform2f(uTbl.pan, panX, panY);
        gl.uniform1f(uTbl.span, bounds.span);
        gl.uniform3f(uTbl.sun, sunArr[0], sunArr[1], sunArr[2]);
        gl.uniform1f(uTbl.baseZ, z0);
        gl.uniform1f(uTbl.shd, 0.0);
        const tcm = opts.tblColorMode === 'string' ? 4.0 : opts.tblColorMode === 'grading_cutfill' ? 3.0 : (opts.tblColorMode === 'mppt_cluster' ? 2.0 : (opts.tblColorMode === 'shadow_heatmap' ? 1.0 : 0.0));
        gl.uniform1f(uTbl.tblColMode, tcm);
        gl.bindVertexArray(tblInst.vao);
        gl.drawArraysInstanced(gl.TRIANGLES, 0, 6, tblInst.count);
      }
      gl.bindVertexArray(null);
      return performance.now() - t0;
    },
  };
}
"""

MCP_APP_BRIDGE_JS = r"""
if (window.parent && window.parent !== window) {
  window.addEventListener('message', (ev) => {
    const msg = ev && ev.data;
    if (!msg || typeof msg !== 'object' || msg.jsonrpc !== '2.0') return;
    if (msg.id === 1 && msg.result) {
      window.parent.postMessage({ jsonrpc: '2.0', method: 'ui/notifications/initialized', params: {} }, '*');
    } else if (msg.method === 'ping' && msg.id !== undefined) {
      window.parent.postMessage({ jsonrpc: '2.0', id: msg.id, result: {} }, '*');
    } else if (msg.method === 'ui/notifications/tool-result' && msg.params) {
      const scRes = msg.params.structuredContent || {};
      const uri = (msg.params._meta && msg.params._meta.ui && msg.params._meta.ui.resourceUri) || scRes.mcp_app_resource_uri || '';
      const freshName = scRes.preview_html_name || scRes.interactive_3d_preview_name || '';
      if (freshName && freshName !== __PVSYST_SELF_NAME__) {
        let b = document.getElementById('mcpRefreshBanner');
        if (!b) {
          b = document.createElement('div');
          b.id = 'mcpRefreshBanner';
          b.style.cssText = 'background:#0ea5e9;color:#082f49;padding:6px 14px;font-size:12px;font-weight:600;';
          document.body.insertBefore(b, document.body.firstChild);
        }
        b.setAttribute('data-mcp-resource-uri', String(uri || freshName));
        b.textContent = `Updated preview ready: ${uri || freshName} (re-read resource to refresh)`;
      }
    }
  });
  window.parent.postMessage({
    jsonrpc: '2.0', id: 1, method: 'ui/initialize',
    params: { protocolVersion: '2026-01-26', appInfo: { name: 'pvsyst-preview', version: __PVSYST_APP_VERSION__ }, appCapabilities: {} },
  }, '*');
}
"""


def canvas_render_js(webgl2_js: str) -> str:
    return f"""
// --- 3D Orbit Camera & Solar Shadow Engine (pure offline Canvas 2D, textContent-only HUD) ---
const sc = DATA.scene;
let cam = {{ yaw: -0.65, pitch: 0.62, zoom: 1.0, panX: 0, panY: 0 }};
let cx = 0, cy = 0, cz = 0, span = 100;
function tableCorners(t) {{
  return t.corners || [];
}}
(function initBounds() {{
  let minX = Infinity, maxX = -Infinity, minY = Infinity, maxY = -Infinity, minZ = 0, maxZ = 0, hasXY = false;
  function addXY(x, y, z) {{
    if (typeof x === 'number' && Number.isFinite(x) && typeof y === 'number' && Number.isFinite(y)) {{
      if (x < minX) minX = x; if (x > maxX) maxX = x; if (y < minY) minY = y; if (y > maxY) maxY = y; hasXY = true;
    }}
    if (typeof z === 'number' && Number.isFinite(z)) {{ if (z < minZ) minZ = z; if (z > maxZ) maxZ = z; }}
  }}
  (sc.site_polygon || []).forEach(p => addXY(p[0], p[1]));
  (sc.terrain_verts || []).forEach(v => addXY(v[0], v[1], v[2]));
  (sc.tables || []).forEach(t => tableCorners(t).forEach(p => addXY(p[0], p[1], p[2])));
  [...(sc.obstacles || []), ...(sc.roof_meshes || [])].forEach(o => (o.vertices || []).forEach(p => addXY(...p)));
  const ov0 = DATA.overlays;
  if (ov0) {{
    const addLn = ln => ln.forEach(p => addXY(p[0], p[1], p.length >= 3 ? p[2] : null));
    (ov0.drainage || []).forEach(addLn); (ov0.roads || []).forEach(addLn); (ov0.fence || []).forEach(p => addXY(p[0], p[1], p.length >= 3 ? p[2] : null));
    (ov0.flood_markers || []).forEach(m => addXY(m.x, m.y, m.z));
    (ov0.clashes || []).forEach(m => addXY(m.x, m.y, m.z));
    (ov0.wind_zones || []).forEach(m => addXY(m.x, m.y, m.elev));
  }}
  if (hasXY) {{
    cx = (minX + maxX) / 2; cy = (minY + maxY) / 2; cz = (minZ + maxZ) / 2;
    span = Math.max(20, maxX - minX, maxY - minY);
  }}
}})();
function resetCam(top) {{ cam = top ? {{ yaw:0, pitch:1.52, zoom:1.05, panX:0, panY:0 }} : {{ yaw:-0.65, pitch:0.62, zoom:1.0, panX:0, panY:0 }}; render3D(); }}
const cv3 = document.getElementById('view3d'), ctx3 = cv3.getContext('2d'), cv3Gl = document.getElementById('view3dGl');
{webgl2_js}
const glRenderer = (typeof createWebGL2Renderer === 'function' && cv3Gl) ? createWebGL2Renderer(cv3Gl, sc, {{ cx, cy, cz, span }}) : null;
let dragMode = null, lx = 0, ly = 0;
[cv3, cv3Gl].filter(Boolean).forEach(el => {{
  el.addEventListener('contextmenu', e => e.preventDefault());
  el.addEventListener('mousedown', e => {{ dragMode = (e.button === 2 || e.shiftKey) ? 'pan' : 'orbit'; lx = e.clientX; ly = e.clientY; }});
  el.addEventListener('wheel', e => {{ e.preventDefault(); cam.zoom = Math.max(0.25, Math.min(8.0, cam.zoom * (e.deltaY > 0 ? 0.9 : 1.11))); render3D(); }}, {{ passive:false }});
}});
window.addEventListener('mouseup', () => dragMode = null);
window.addEventListener('mousemove', e => {{
  if (!dragMode) return;
  const dx = e.clientX - lx, dy = e.clientY - ly; lx = e.clientX; ly = e.clientY;
  if (dragMode === 'orbit') {{ cam.yaw += dx * 0.008; cam.pitch = Math.max(0.08, Math.min(1.55, cam.pitch + dy * 0.008)); }}
  else {{ cam.panX += dx; cam.panY += dy; }}
  render3D();
}});

function doyToLabel(doy) {{
  const d = new Date(Date.UTC(2025, 0, Math.max(1, Math.min(365, doy))));
  return `${{['Jan','Feb','Mar','Apr','May','Jun','Jul','Aug','Sep','Oct','Nov','Dec'][d.getUTCMonth()]}} ${{d.getUTCDate()}}`;
}}
function solarVec(doy, hour, latDeg) {{
  const decl = 23.44 * Math.PI / 180 * Math.sin(2 * Math.PI * (284 + doy) / 365);
  const lat = latDeg * Math.PI / 180, ha = (hour - 12) * 15 * Math.PI / 180;
  const sinAlt = Math.sin(lat) * Math.sin(decl) + Math.cos(lat) * Math.cos(decl) * Math.cos(ha);
  const alt = Math.asin(Math.max(-1, Math.min(1, sinAlt)));
  const cosAz = (Math.sin(decl) - Math.sin(lat) * sinAlt) / Math.max(1e-6, Math.cos(lat) * Math.cos(alt));
  let az = Math.acos(Math.max(-1, Math.min(1, cosAz)));
  if (hour > 12) az = 2 * Math.PI - az;
  // PVsyst native horizontal frame: +X = West (-East), +Y = South (-North), +Z = Up
  return {{ alt, az, sx: -Math.cos(alt) * Math.sin(az), sy: -Math.cos(alt) * Math.cos(az), sz: Math.sin(alt) }};
}}
function tableFill2D(t, mode) {{
  if (t.has_contact) return '#ef4444';
  if (mode === 'string' && t.verified && Array.isArray(t.string_ids) && t.string_ids.length) return ['#0ea5e9','#10b981','#f59e0b','#ef4444','#a855f7','#ec4899'][t.string_ids[0]%6];
  if (mode === 'grading_cutfill' && typeof t.grading_m === 'number') return t.grading_m > 0.02 ? '#dc2626' : (t.grading_m < -0.02 ? '#2563eb' : '#64748b');
  if (mode === 'mppt_cluster' && typeof t.group === 'number') return ['#0ea5e9','#10b981','#f59e0b','#ef4444','#a855f7','#ec4899','#14b8a6','#f97316','#84cc16','#6366f1','#eab308','#06b6d4'][t.group % 12];
  if (mode === 'shadow_heatmap' && typeof t.shade === 'number') return ramp(Math.min(1, t.shade / 35.0));
  return '#1d4ed8';
}}
function project(p) {{
  const x = p[0] - cx, y = p[1] - cy, z = p[2] - cz;
  const cyw = Math.cos(cam.yaw), syw = Math.sin(cam.yaw), cp = Math.cos(cam.pitch), sp = Math.sin(cam.pitch);
  const rx = x * cyw - y * syw, ry0 = x * syw + y * cyw;
  const ry = ry0 * cp + z * sp, rz = -ry0 * sp + z * cp;
  const scf = (Math.min(cv3.width, cv3.height) * 0.72 * cam.zoom) / span;
  return [cv3.width / 2 + cam.panX + rx * scf, cv3.height / 2 + cam.panY - rz * scf, ry];
}}
function ramp(t) {{
  const c = Math.max(0, Math.min(1, t));
  const r = Math.round(30 + 215 * c), g = Math.round(110 + 110 * (1 - Math.abs(c - 0.5) * 2)), b = Math.round(190 * (1 - c));
  return `rgb(${{r}},${{g}},${{b}})`;
}}
function drawPoly(pts3, fill, stroke, lw=1) {{
  const ps = pts3.map(project);
  ctx3.beginPath(); ps.forEach((p, i) => i ? ctx3.lineTo(p[0], p[1]) : ctx3.moveTo(p[0], p[1])); ctx3.closePath();
  if (fill) {{ ctx3.fillStyle = fill; ctx3.fill(); }}
  if (stroke) {{ ctx3.strokeStyle = stroke; ctx3.lineWidth = lw; ctx3.stroke(); }}
}}
if (sc.has_shading_data && document.getElementById('selTableColor')) document.getElementById('selTableColor').value = 'shadow_heatmap';
function render3D() {{
  const doy = +document.getElementById('slDay').value, h = +document.getElementById('slHour').value;
  document.getElementById('lblDay').textContent = doyToLabel(doy); document.getElementById('lblHour').textContent = h.toFixed(1);
  const latDeg = sc.latitude_deg ?? 35;
  const sun = solarVec(doy, h, latDeg), colMode = document.getElementById('selColor').value;
  const tblColorMode = (document.getElementById('selTableColor') || {{ value: 'array' }}).value;
  const showShd = document.getElementById('chkShadows').checked && sun.sz > 0.04, showTin = document.getElementById('chkTin').checked;
  const areaTxt = sc.area_m2 !== null && sc.area_m2 !== undefined ? `${{sc.area_m2}} m2` : '-', shdNote = sc.terrain_tris.length ? ' (flat-ground shadow proj.)' : '';
  const shdSum = sc.shade_mppt_summary ? `\nBVH Shading: ${{sc.shade_mppt_summary.overall_beam_loss_pct}}% avg | MPPT groups: ${{sc.shade_mppt_summary.group_count}} (var -${{sc.shade_mppt_summary.variance_reduction_pct}}%)` : '';
  const engReq = (document.getElementById('selEngine') || {{ value: 'auto' }}).value;
  if (glRenderer && engReq !== 'canvas2d') {{
    cv3.style.display = 'none'; cv3Gl.style.display = 'block';
    const dtMs = glRenderer.render(cam, sun, {{ showTin, showShadows: showShd, colMode, tblColorMode }});
    const fps = Math.min(240, Math.round(1000 / Math.max(0.5, dtMs)));
    document.getElementById('hud3d').textContent = `Renderer: WebGL2 GPU (${{dtMs.toFixed(1)}} ms · ~${{fps}} fps) | Site: ${{areaTxt}} | Tables: ${{sc.tables.length}} | Exclusions: ${{sc.exclusion_zones.length}}\nDEM: ${{sc.terrain_tris.length}} tris (${{sc.elev_range[0]}}-${{sc.elev_range[1]}} m, max slope ${{sc.max_slope_deg}} deg)\nSun (${{doyToLabel(doy)}} ${{h.toFixed(1)}}h): Alt ${{(sun.alt*180/Math.PI).toFixed(1)}} deg / Az ${{(sun.az*180/Math.PI).toFixed(1)}} deg (Lat ${{latDeg}} deg)${{shdNote}}${{shdSum}}`;
    if (typeof renderSiteOverlays === 'function') renderSiteOverlays(); if (typeof renderTableInteractOverlay === 'function') renderTableInteractOverlay();
    return;
  }}
  if (cv3Gl) cv3Gl.style.display = 'none';
  cv3.style.display = 'block';
  const t2d0 = performance.now();
  ctx3.clearRect(0, 0, cv3.width, cv3.height);
  const faces = [];
  if (showTin && sc.terrain_tris.length) {{
    const z0 = sc.elev_range[0], dz = Math.max(0.1, sc.elev_range[1] - z0);
    sc.terrain_tris.forEach((tri, idx) => {{
      const pts = tri.map(vi => sc.terrain_verts[vi]);
      const zAvg = (pts[0][2] + pts[1][2] + pts[2][2]) / 3;
      const t = colMode === 'slope' ? (sc.terrain_slopes[idx] / 25.0) : ((zAvg - z0) / dz);
      faces.push({{ pts, depth: (project(pts[0])[2]+project(pts[1])[2]+project(pts[2])[2])/3 - 1000, fill: ramp(t), stroke: 'rgba(15,23,42,0.28)' }});
    }});
  }}
  const baseZ = sc.elev_range[0] || 0;
  function castShadow(pts) {{
    const k = Math.min(8.0, 1.0 / Math.max(0.08, sun.sz));
    return pts.map(p => {{ const dz = Math.max(0, p[2] - baseZ); return [p[0] - sun.sx * dz * k, p[1] - sun.sy * dz * k, baseZ + 0.02]; }});
  }}
  (sc.tables || []).forEach(t => {{
    const pts = tableCorners(t);
    if (showShd) faces.push({{ pts: castShadow(pts), depth: -500, fill: 'rgba(2,6,23,0.42)', stroke: null }});
    faces.push({{ pts, depth: pts.reduce((a,p)=>a+project(p)[2],0)/4, fill: tableFill2D(t, tblColorMode), stroke: '#93c5fd' }});
  }});
  [...(sc.obstacles || []), ...(sc.roof_meshes || [])].forEach(o => (o.triangles || []).forEach(tri => {{
    const pts = tri.map(i => o.vertices[i]);
    if (showShd) faces.push({{pts:castShadow(pts),depth:-490,fill:'rgba(2,6,23,0.4)'}});
    faces.push({{pts,depth:pts.reduce((d,p)=>d+project(p)[2],0)/3,fill:'#64748b',stroke:'#94a3b8'}});
  }}));
  faces.sort((a, b) => a.depth - b.depth);
  faces.forEach(f => drawPoly(f.pts, f.fill, f.stroke, 0.8));
  if (sc.site_polygon.length >= 3) drawPoly(sc.site_polygon.map(p => [p[0], p[1], baseZ + 0.05]), null, '#22c55e', 2.2);
  (sc.exclusion_zones || []).forEach(ex => drawPoly(ex.map(p => [p[0], p[1], baseZ + 0.08]), 'rgba(239,68,68,0.28)', '#ef4444', 1.8));
  (sc.mv_routes || []).forEach(rt => {{ const pts = (rt.points || []).map(project); if (pts.length >= 2) {{ ctx3.beginPath(); pts.forEach((p, i) => i ? ctx3.lineTo(p[0], p[1]) : ctx3.moveTo(p[0], p[1])); ctx3.strokeStyle = '#f97316'; ctx3.lineWidth = 2.0; ctx3.stroke(); }} }});
  (sc.mv_transformers || []).forEach(tx => drawPoly([[tx.x-2,tx.y-1.5,tx.z||baseZ],[tx.x+2,tx.y-1.5,tx.z||baseZ],[tx.x+2,tx.y+1.5,tx.z||baseZ],[tx.x-2,tx.y+1.5,tx.z||baseZ]], 'rgba(250,204,21,0.5)', '#facc15', 1.6));
  const dt2d = performance.now() - t2d0;
  document.getElementById('hud3d').textContent = `Renderer: Canvas 2D (${{dt2d.toFixed(1)}} ms) | Site: ${{areaTxt}} | Tables: ${{sc.tables.length}} | Exclusions: ${{sc.exclusion_zones.length}}\nDEM: ${{sc.terrain_tris.length}} tris (${{sc.elev_range[0]}}-${{sc.elev_range[1]}} m, max slope ${{sc.max_slope_deg}} deg)\nSun: Alt ${{(sun.alt*180/Math.PI).toFixed(1)}} deg / Az ${{(sun.az*180/Math.PI).toFixed(1)}} deg (Lat ${{latDeg}} deg)${{shdNote}}`;
  if (typeof renderSiteOverlays === 'function') renderSiteOverlays(); if (typeof renderTableInteractOverlay === 'function') renderTableInteractOverlay();
}}
"""
