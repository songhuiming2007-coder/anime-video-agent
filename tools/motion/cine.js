// 风格中立的 WebGL2 光学原语库，由 tools/motion_render.py 在 gl.js 之后注入。
// 不绑定任何固定色板、皮肤或版式；不使用时不分配任何 FBO，对 Canvas 2D / SVG 场景零开销。
// 提供：HDR 浮点目标、GPU 线性空间 180° 快门运动模糊累加、5 级 CoD 13-tap 降采样 + 9-tap 帐篷升采样 Bloom、
// 水平 Anamorphic 光晕、可选 ACES Filmic 色调映射（toneMapMix 默认 0.0 无损直通原片）、各向异性纹理加载、
// 3D 物理展板盒体几何与 4x4 矩阵求逆。

(() => {
  const ROOT = typeof window !== 'undefined' ? window : globalThis;

  // 1080p 下 5 级降采样（1/2 → 1/32，最底层 60×33）可覆盖平滑宽光晕衰减，再增层级收益递减。
  const BLOOM_LEVELS = 5;
  // 电影摄影机标准 180° 快门角：每帧曝光占帧间隔 50%，消除 24fps 快推/闪回频闪且不过糊。
  const DEFAULT_SHUTTER_ANGLE = 180;
  // 倾斜 3D 展板与粗糙地面各向异性过滤上限（主流 WebGL2 实现均支持 ≥ 8）。
  const MAX_ANISO = 8;

  const FS_QUAD_VS = `#version 300 es
  in vec2 a_pos;
  out vec2 v_uv;
  void main() {
    v_uv = a_pos * 0.5 + 0.5;
    gl_Position = vec4(a_pos, 0.0, 1.0);
  }`;

  const ACCUM_FS = `#version 300 es
  precision highp float;
  in vec2 v_uv;
  uniform sampler2D u_tex;
  uniform float u_weight;
  out vec4 o_col;
  void main() {
    vec4 c = texture(u_tex, v_uv);
    o_col = vec4(c.rgb * u_weight, 1.0);
  }`;

  // 软膝亮部提取（含 Karis 权重抑制单像素萤火虫闪烁；knee 钳制在 threshold 内防暗底反抬灰雾）
  const PREFILTER_FS = `#version 300 es
  precision highp float;
  in vec2 v_uv;
  uniform sampler2D u_tex;
  uniform float u_threshold;
  uniform float u_knee;
  uniform vec2 u_texel;
  out vec4 o_col;

  vec3 sampleBox(vec2 uv) {
    vec3 a = texture(u_tex, uv + vec2(-1.0, -1.0) * u_texel).rgb;
    vec3 b = texture(u_tex, uv + vec2( 1.0, -1.0) * u_texel).rgb;
    vec3 c = texture(u_tex, uv + vec2(-1.0,  1.0) * u_texel).rgb;
    vec3 d = texture(u_tex, uv + vec2( 1.0,  1.0) * u_texel).rgb;
    float wa = 1.0 / (1.0 + max(a.r, max(a.g, a.b)));
    float wb = 1.0 / (1.0 + max(b.r, max(b.g, b.b)));
    float wc = 1.0 / (1.0 + max(c.r, max(c.g, c.b)));
    float wd = 1.0 / (1.0 + max(d.r, max(d.g, d.b)));
    return (a * wa + b * wb + c * wc + d * wd) / max(wa + wb + wc + wd, 1e-5);
  }

  void main() {
    vec3 c = clamp(sampleBox(v_uv), vec3(0.0), vec3(16.0));
    float br = max(c.r, max(c.g, c.b));
    float thresh = max(u_threshold, 0.0);
    float knee = min(max(u_knee, 1e-4), max(thresh, 1e-4));
    float soft = clamp(br - thresh + knee, 0.0, 2.0 * knee);
    soft = (soft * soft) / (4.0 * knee + 1e-5);
    float contrib = max(soft, br - thresh) / max(br, 1e-5);
    o_col = vec4(c * contrib, 1.0);
  }`;

  // CoD 13-tap 能量守恒降采样
  const DOWN_FS = `#version 300 es
  precision highp float;
  in vec2 v_uv;
  uniform sampler2D u_tex;
  uniform vec2 u_texel;
  out vec4 o_col;
  void main() {
    vec2 t = u_texel;
    vec3 a = texture(u_tex, v_uv + vec2(-2.0,  2.0) * t).rgb;
    vec3 b = texture(u_tex, v_uv + vec2( 0.0,  2.0) * t).rgb;
    vec3 c = texture(u_tex, v_uv + vec2( 2.0,  2.0) * t).rgb;
    vec3 d = texture(u_tex, v_uv + vec2(-2.0,  0.0) * t).rgb;
    vec3 e = texture(u_tex, v_uv).rgb;
    vec3 f = texture(u_tex, v_uv + vec2( 2.0,  0.0) * t).rgb;
    vec3 g = texture(u_tex, v_uv + vec2(-2.0, -2.0) * t).rgb;
    vec3 h = texture(u_tex, v_uv + vec2( 0.0, -2.0) * t).rgb;
    vec3 i = texture(u_tex, v_uv + vec2( 2.0, -2.0) * t).rgb;
    vec3 j = texture(u_tex, v_uv + vec2(-1.0,  1.0) * t).rgb;
    vec3 k = texture(u_tex, v_uv + vec2( 1.0,  1.0) * t).rgb;
    vec3 l = texture(u_tex, v_uv + vec2(-1.0, -1.0) * t).rgb;
    vec3 m = texture(u_tex, v_uv + vec2( 1.0, -1.0) * t).rgb;
    vec3 col = e * 0.125;
    col += (a + c + g + i) * 0.03125;
    col += (b + d + f + h) * 0.0625;
    col += (j + k + l + m) * 0.125;
    o_col = vec4(col, 1.0);
  }`;

  // CoD 9-tap 帐篷升采样 + 与高层级相加（最终合成处除以 BLOOM_LEVELS 保证能量守恒）
  const UP_FS = `#version 300 es
  precision highp float;
  in vec2 v_uv;
  uniform sampler2D u_low;
  uniform sampler2D u_high;
  uniform vec2 u_texel;
  uniform float u_radius;
  out vec4 o_col;
  void main() {
    vec2 d = u_texel * u_radius;
    vec3 s = vec3(0.0);
    s += texture(u_low, v_uv + vec2(-d.x,  d.y)).rgb * 1.0;
    s += texture(u_low, v_uv + vec2( 0.0,  d.y)).rgb * 2.0;
    s += texture(u_low, v_uv + vec2( d.x,  d.y)).rgb * 1.0;
    s += texture(u_low, v_uv + vec2(-d.x,  0.0)).rgb * 2.0;
    s += texture(u_low, v_uv).rgb * 4.0;
    s += texture(u_low, v_uv + vec2( d.x,  0.0)).rgb * 2.0;
    s += texture(u_low, v_uv + vec2(-d.x, -d.y)).rgb * 1.0;
    s += texture(u_low, v_uv + vec2( 0.0, -d.y)).rgb * 2.0;
    s += texture(u_low, v_uv + vec2( d.x, -d.y)).rgb * 1.0;
    vec3 hi = texture(u_high, v_uv).rgb;
    o_col = vec4(hi + s * (1.0 / 16.0), 1.0);
  }`;

  const STREAK_FS = `#version 300 es
  precision highp float;
  in vec2 v_uv;
  uniform sampler2D u_tex;
  uniform vec2 u_texel;
  uniform float u_spread;
  out vec4 o_col;
  void main() {
    vec3 acc = vec3(0.0);
    float wsum = 0.0;
    for (int i = -8; i <= 8; i++) {
      float fi = float(i);
      float w = exp(-0.14 * fi * fi);
      acc += texture(u_tex, v_uv + vec2(fi * u_texel.x * u_spread, 0.0)).rgb * w;
      wsum += w;
    }
    o_col = vec4(acc / wsum, 1.0);
  }`;

  const FINAL_FS = `#version 300 es
  precision highp float;
  in vec2 v_uv;
  uniform sampler2D u_scene;
  uniform sampler2D u_bloom;
  uniform sampler2D u_streak;
  uniform vec2 u_res;
  uniform float u_exposure;
  uniform float u_toneMapMix;
  uniform float u_bloomStrength;
  uniform float u_anamorphic;
  uniform vec3 u_anamorphicTint;
  uniform float u_chroma;
  uniform float u_vignette;
  uniform float u_grain;
  uniform float u_contrast;
  uniform float u_saturation;
  uniform vec3 u_tintShadows;
  uniform vec3 u_tintHighlights;
  uniform float u_frame;
  uniform float u_flashMix;
  uniform vec3 u_flashColor;
  out vec4 o_col;

  vec3 acesFilmic(vec3 x) {
    const float a = 2.51;
    const float b = 0.03;
    const float c = 2.43;
    const float d = 0.59;
    const float e = 0.14;
    return clamp((x * (a * x + b)) / (x * (c * x + d) + e), 0.0, 1.0);
  }

  // 标准 IEC 61966-2-1 sRGB OETF，与 WebGL2 SRGB8_ALPHA8 硬件解码严格互逆，保证 toneMapMix=0 时原片色彩零跳变。
  vec3 linearToSrgb(vec3 c) {
    vec3 lo = c * 12.92;
    vec3 hi = 1.055 * pow(max(c, vec3(0.0031308)), vec3(1.0 / 2.4)) - 0.055;
    return mix(lo, hi, step(vec3(0.0031308), c));
  }

  float hash12(vec2 p) {
    vec3 p3 = fract(vec3(p.xyx) * 0.1031);
    p3 += dot(p3, p3.yzx + 33.33);
    return fract((p3.x + p3.y) * p3.z);
  }

  void main() {
    vec2 centered = v_uv - 0.5;
    float r2 = dot(centered, centered);
    vec2 caShift = centered * (u_chroma * (0.35 + 1.8 * r2));
    vec3 sceneCol;
    if (u_chroma > 1e-5) {
      float sr = texture(u_scene, v_uv + caShift).r;
      float sg = texture(u_scene, v_uv).g;
      float sb = texture(u_scene, v_uv - caShift).b;
      sceneCol = vec3(sr, sg, sb);
    } else {
      sceneCol = texture(u_scene, v_uv).rgb;
    }

    vec3 hdr = sceneCol;
    if (u_bloomStrength > 1e-5) {
      // 5 级升采样累加按 BLOOM_LEVELS 归一，避免大面积亮部被放大 5 倍过曝
      hdr += texture(u_bloom, v_uv).rgb * (u_bloomStrength / ${BLOOM_LEVELS}.0);
    }
    if (u_anamorphic > 1e-5) {
      hdr += texture(u_streak, v_uv).rgb * u_anamorphicTint * u_anamorphic;
    }

    hdr *= u_exposure;

    float lumL = dot(hdr, vec3(0.2126, 0.7152, 0.0722));
    float hiW = smoothstep(0.18, 1.4, lumL);
    hdr *= mix(u_tintShadows, u_tintHighlights, hiW);

    if (u_vignette > 1e-5) {
      vec2 vigUV = centered * vec2(1.0, u_res.y / u_res.x) * 1.65;
      float vig = pow(clamp(1.0 - dot(vigUV, vigUV) * u_vignette, 0.0, 1.0), 1.6);
      hdr *= mix(1.0, vig, 0.85);
    }

    vec3 lin = max(hdr, vec3(0.0));
    vec3 mapped = mix(clamp(lin, 0.0, 1.0), acesFilmic(lin), clamp(u_toneMapMix, 0.0, 1.0));

    // 先编码至感知 sRGB 空间再做对比度、饱和度与胶片颗粒，防止暗部被线性对比度截死触发 blackdetect
    vec3 col = linearToSrgb(clamp(mapped, 0.0, 1.0));
    col = clamp((col - 0.5) * u_contrast + 0.5, 0.0, 1.0);
    float luma = dot(col, vec3(0.2126, 0.7152, 0.0722));
    col = mix(vec3(luma), col, u_saturation);

    if (u_grain > 1e-5) {
      vec2 px = floor(v_uv * u_res);
      float seed = u_frame * 17.31;
      float n1 = hash12(px + vec2(seed, seed * 0.73)) - 0.5;
      float n2 = hash12(px * 0.5 + vec2(seed * 1.37, 11.1)) - 0.5;
      float g = (n1 * 0.65 + n2 * 0.35) * u_grain * (0.45 + 0.9 * (1.0 - luma));
      col = clamp(col + vec3(g), 0.0, 1.0);
    }

    if (u_flashMix > 1e-5) {
      col = mix(col, clamp(u_flashColor, 0.0, 1.0), clamp(u_flashMix, 0.0, 1.0));
    }

    o_col = vec4(clamp(col, 0.0, 1.0), 1.0);
  }`;

  // 解析 MOTION.fps（兼容 "24000/1001" 分数字符串与有限正数），避免 1 / "24000/1001" 变成 NaN。
  function parseFps(raw, fallback = 24000 / 1001) {
    if (typeof raw === 'number') {
      return Number.isFinite(raw) && raw > 0 ? raw : fallback;
    }
    if (typeof raw === 'string') {
      const s = raw.trim();
      if (s.includes('/')) {
        const parts = s.split('/');
        if (parts.length === 2) {
          const num = Number(parts[0]);
          const den = Number(parts[1]);
          if (Number.isFinite(num) && Number.isFinite(den) && num > 0 && den > 0) {
            return num / den;
          }
        }
        return fallback;
      }
      const v = Number(s);
      return Number.isFinite(v) && v > 0 ? v : fallback;
    }
    return fallback;
  }

  // 列主序 4x4 矩阵求逆（伴随矩阵法，供相机射线重建与镜面反射计算）；奇异矩阵显式抛 RangeError。
  function invertMat4(m) {
    if (!m || m.length < 16) {
      throw new RangeError('cine.invertMat4: 需要长度至少为 16 的列主序矩阵');
    }
    const out = new Float32Array(16);
    const a00 = m[0],  a01 = m[1],  a02 = m[2],  a03 = m[3];
    const a10 = m[4],  a11 = m[5],  a12 = m[6],  a13 = m[7];
    const a20 = m[8],  a21 = m[9],  a22 = m[10], a23 = m[11];
    const a30 = m[12], a31 = m[13], a32 = m[14], a33 = m[15];

    const b00 = a00 * a11 - a01 * a10;
    const b01 = a00 * a12 - a02 * a10;
    const b02 = a00 * a13 - a03 * a10;
    const b03 = a01 * a12 - a02 * a11;
    const b04 = a01 * a13 - a03 * a11;
    const b05 = a02 * a13 - a03 * a12;
    const b06 = a20 * a31 - a21 * a30;
    const b07 = a20 * a32 - a22 * a30;
    const b08 = a20 * a33 - a23 * a30;
    const b09 = a21 * a32 - a22 * a31;
    const b10 = a21 * a33 - a23 * a31;
    const b11 = a22 * a33 - a23 * a32;

    const det = b00 * b11 - b01 * b10 + b02 * b09 + b03 * b08 - b04 * b07 + b05 * b06;
    if (!Number.isFinite(det) || Math.abs(det) < 1e-10) {
      throw new RangeError(`cine.invertMat4: 矩阵奇异，不可求逆 (det=${det})`);
    }
    const invDet = 1.0 / det;
    out[0]  = ( a11 * b11 - a12 * b10 + a13 * b09) * invDet;
    out[1]  = ( a02 * b10 - a01 * b11 - a03 * b09) * invDet;
    out[2]  = ( a31 * b05 - a32 * b04 + a33 * b03) * invDet;
    out[3]  = ( a22 * b04 - a21 * b05 - a23 * b03) * invDet;
    out[4]  = ( a12 * b08 - a10 * b11 - a13 * b07) * invDet;
    out[5]  = ( a00 * b11 - a02 * b08 + a03 * b07) * invDet;
    out[6]  = ( a32 * b02 - a30 * b05 - a33 * b01) * invDet;
    out[7]  = ( a20 * b05 - a22 * b02 + a23 * b01) * invDet;
    out[8]  = ( a10 * b10 - a11 * b08 + a13 * b06) * invDet;
    out[9]  = ( a01 * b08 - a00 * b10 - a03 * b06) * invDet;
    out[10] = ( a30 * b04 - a31 * b02 + a33 * b00) * invDet;
    out[11] = ( a21 * b02 - a20 * b04 - a23 * b00) * invDet;
    out[12] = ( a11 * b07 - a10 * b09 - a12 * b06) * invDet;
    out[13] = ( a00 * b09 - a01 * b07 + a02 * b06) * invDet;
    out[14] = ( a31 * b01 - a30 * b03 - a32 * b00) * invDet;
    out[15] = ( a20 * b03 - a21 * b01 + a22 * b00) * invDet;
    return out;
  }

  function createHDRTarget(gl, w, h, withDepth = false) {
    // WebGL2 浮点渲染目标扩展是 opt-in 的，独立调用前必须启用，否则 FBO 必报 INCOMPLETE_ATTACHMENT。
    const hasFloat =
      gl.getExtension('EXT_color_buffer_float') ||
      gl.getExtension('EXT_color_buffer_half_float');
    if (!hasFloat) {
      throw new Error('cine.createHDRTarget: WebGL2 缺少 EXT_color_buffer_float / EXT_color_buffer_half_float 扩展');
    }
    gl.getExtension('OES_texture_float_linear');

    const tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.texImage2D(gl.TEXTURE_2D, 0, gl.RGBA16F, w, h, 0, gl.RGBA, gl.HALF_FLOAT, null);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, gl.CLAMP_TO_EDGE);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, gl.CLAMP_TO_EDGE);

    const fbo = gl.createFramebuffer();
    gl.bindFramebuffer(gl.FRAMEBUFFER, fbo);
    gl.framebufferTexture2D(gl.FRAMEBUFFER, gl.COLOR_ATTACHMENT0, gl.TEXTURE_2D, tex, 0);

    let depthRb = null;
    if (withDepth) {
      depthRb = gl.createRenderbuffer();
      gl.bindRenderbuffer(gl.RENDERBUFFER, depthRb);
      gl.renderbufferStorage(gl.RENDERBUFFER, gl.DEPTH_COMPONENT24, w, h);
      gl.framebufferRenderbuffer(gl.FRAMEBUFFER, gl.DEPTH_ATTACHMENT, gl.RENDERBUFFER, depthRb);
    }

    const status = gl.checkFramebufferStatus(gl.FRAMEBUFFER);
    gl.bindFramebuffer(gl.FRAMEBUFFER, null);
    gl.bindTexture(gl.TEXTURE_2D, null);
    if (withDepth) {
      gl.bindRenderbuffer(gl.RENDERBUFFER, null);
    }
    if (status !== gl.FRAMEBUFFER_COMPLETE) {
      gl.deleteFramebuffer(fbo);
      gl.deleteTexture(tex);
      if (depthRb) gl.deleteRenderbuffer(depthRb);
      throw new Error(`cine.createHDRTarget: FBO 不完整 (${status})`);
    }
    return {
      fbo,
      tex,
      depthRb,
      w,
      h,
      dispose() {
        gl.deleteFramebuffer(fbo);
        gl.deleteTexture(tex);
        if (depthRb) gl.deleteRenderbuffer(depthRb);
      },
    };
  }

  function createTexture(gl, source, opts = {}) {
    const {
      srgb = false,
      mipmap = true,
      clamp = true,
      flipY = true,
      aniso = MAX_ANISO,
    } = opts;
    const tex = gl.createTexture();
    gl.bindTexture(gl.TEXTURE_2D, tex);
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, flipY ? 1 : 0);
    const internalFmt = srgb ? gl.SRGB8_ALPHA8 : gl.RGBA8;
    gl.texImage2D(gl.TEXTURE_2D, 0, internalFmt, gl.RGBA, gl.UNSIGNED_BYTE, source);
    const wrap = clamp ? gl.CLAMP_TO_EDGE : gl.REPEAT;
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_S, wrap);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_WRAP_T, wrap);
    gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MAG_FILTER, gl.LINEAR);
    if (mipmap) {
      gl.generateMipmap(gl.TEXTURE_2D);
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR_MIPMAP_LINEAR);
      const extAniso =
        gl.getExtension('EXT_texture_filter_anisotropic') ||
        gl.getExtension('WEBKIT_EXT_texture_filter_anisotropic');
      if (extAniso && aniso > 1) {
        const maxA = gl.getParameter(extAniso.MAX_TEXTURE_MAX_ANISOTROPY_EXT) || 1;
        gl.texParameterf(gl.TEXTURE_2D, extAniso.TEXTURE_MAX_ANISOTROPY_EXT, Math.min(aniso, maxA));
      }
    } else {
      gl.texParameteri(gl.TEXTURE_2D, gl.TEXTURE_MIN_FILTER, gl.LINEAR);
    }
    gl.pixelStorei(gl.UNPACK_FLIP_Y_WEBGL, 0);
    return tex;
  }

  function loadImage(url) {
    if (!url || typeof url !== 'string') {
      return Promise.reject(new Error('cine.loadImage: 缺少有效图片 URL（检查 MOTION.assets 与 --asset）'));
    }
    return new Promise((resolve, reject) => {
      const img = new Image();
      img.onload = () => resolve(img);
      img.onerror = () => reject(new Error(`cine.loadImage: 图片加载失败 ${url}`));
      img.src = url;
    });
  }

  // 3D 物理展板盒体几何（中心在原点，正面朝 +Z，带独立法线与 UV）：
  // 顶点布局：location 0=pos(3), 1=normal(3), 2=uv(2), 3=faceId(1: 0=正面, 1=侧边, 2=背面)
  function createSlabMesh(gl, width, height, thickness) {
    const hw = width * 0.5;
    const hh = height * 0.5;
    const hd = thickness * 0.5;
    const verts = [];
    const idx = [];
    let vOff = 0;

    function pushQuad(p0, p1, p2, p3, n, uv0, uv1, uv2, uv3, faceId) {
      verts.push(...p0, ...n, ...uv0, faceId);
      verts.push(...p1, ...n, ...uv1, faceId);
      verts.push(...p2, ...n, ...uv2, faceId);
      verts.push(...p3, ...n, ...uv3, faceId);
      idx.push(vOff, vOff + 1, vOff + 2, vOff, vOff + 2, vOff + 3);
      vOff += 4;
    }

    pushQuad([-hw, -hh, hd], [hw, -hh, hd], [hw, hh, hd], [-hw, hh, hd], [0, 0, 1], [0, 0], [1, 0], [1, 1], [0, 1], 0);
    pushQuad([hw, -hh, -hd], [-hw, -hh, -hd], [-hw, hh, -hd], [hw, hh, -hd], [0, 0, -1], [0, 0], [1, 0], [1, 1], [0, 1], 2);
    pushQuad([hw, -hh, hd], [hw, -hh, -hd], [hw, hh, -hd], [hw, hh, hd], [1, 0, 0], [0, 0], [1, 0], [1, 1], [0, 1], 1);
    pushQuad([-hw, -hh, -hd], [-hw, -hh, hd], [-hw, hh, hd], [-hw, hh, -hd], [-1, 0, 0], [0, 0], [1, 0], [1, 1], [0, 1], 1);
    pushQuad([-hw, hh, hd], [hw, hh, hd], [hw, hh, -hd], [-hw, hh, -hd], [0, 1, 0], [0, 0], [1, 0], [1, 1], [0, 1], 1);
    pushQuad([-hw, -hh, -hd], [hw, -hh, -hd], [hw, -hh, hd], [-hw, -hh, hd], [0, -1, 0], [0, 0], [1, 0], [1, 1], [0, 1], 1);

    const vao = gl.createVertexArray();
    gl.bindVertexArray(vao);
    const vbo = gl.createBuffer();
    gl.bindBuffer(gl.ARRAY_BUFFER, vbo);
    gl.bufferData(gl.ARRAY_BUFFER, new Float32Array(verts), gl.STATIC_DRAW);
    const ebo = gl.createBuffer();
    gl.bindBuffer(gl.ELEMENT_ARRAY_BUFFER, ebo);
    gl.bufferData(gl.ELEMENT_ARRAY_BUFFER, new Uint16Array(idx), gl.STATIC_DRAW);

    const stride = 9 * 4;
    gl.enableVertexAttribArray(0);
    gl.vertexAttribPointer(0, 3, gl.FLOAT, false, stride, 0);
    gl.enableVertexAttribArray(1);
    gl.vertexAttribPointer(1, 3, gl.FLOAT, false, stride, 3 * 4);
    gl.enableVertexAttribArray(2);
    gl.vertexAttribPointer(2, 2, gl.FLOAT, false, stride, 6 * 4);
    gl.enableVertexAttribArray(3);
    gl.vertexAttribPointer(3, 1, gl.FLOAT, false, stride, 8 * 4);
    gl.bindVertexArray(null);

    return {
      vao,
      count: idx.length,
      draw() {
        gl.bindVertexArray(vao);
        gl.drawElements(gl.TRIANGLES, idx.length, gl.UNSIGNED_SHORT, 0);
        gl.bindVertexArray(null);
      },
      dispose() {
        gl.deleteVertexArray(vao);
        gl.deleteBuffer(vbo);
        gl.deleteBuffer(ebo);
      },
    };
  }

  function _captureGLState(gl) {
    return {
      depth: gl.isEnabled(gl.DEPTH_TEST),
      blend: gl.isEnabled(gl.BLEND),
      cull: gl.isEnabled(gl.CULL_FACE),
      scissor: gl.isEnabled(gl.SCISSOR_TEST),
      stencil: gl.isEnabled(gl.STENCIL_TEST),
      blendSrcRgb: gl.getParameter(gl.BLEND_SRC_RGB),
      blendDstRgb: gl.getParameter(gl.BLEND_DST_RGB),
      blendSrcAlpha: gl.getParameter(gl.BLEND_SRC_ALPHA),
      blendDstAlpha: gl.getParameter(gl.BLEND_DST_ALPHA),
      blendEqRgb: gl.getParameter(gl.BLEND_EQUATION_RGB),
      blendEqAlpha: gl.getParameter(gl.BLEND_EQUATION_ALPHA),
      activeTex: gl.getParameter(gl.ACTIVE_TEXTURE),
    };
  }

  function _setEnabled(gl, cap, on) {
    if (on) gl.enable(cap);
    else gl.disable(cap);
  }

  function _unbindInternalTextures(gl) {
    gl.activeTexture(gl.TEXTURE0);
    gl.bindTexture(gl.TEXTURE_2D, null);
    gl.activeTexture(gl.TEXTURE1);
    gl.bindTexture(gl.TEXTURE_2D, null);
    gl.activeTexture(gl.TEXTURE2);
    gl.bindTexture(gl.TEXTURE_2D, null);
  }

  function _restoreGLState(gl, st) {
    _setEnabled(gl, gl.DEPTH_TEST, st.depth);
    _setEnabled(gl, gl.BLEND, st.blend);
    _setEnabled(gl, gl.CULL_FACE, st.cull);
    _setEnabled(gl, gl.SCISSOR_TEST, st.scissor);
    _setEnabled(gl, gl.STENCIL_TEST, st.stencil);
    if (st.blendSrcRgb != null && st.blendDstRgb != null) {
      if (typeof gl.blendFuncSeparate === 'function' && st.blendSrcAlpha != null && st.blendDstAlpha != null) {
        gl.blendFuncSeparate(st.blendSrcRgb, st.blendDstRgb, st.blendSrcAlpha, st.blendDstAlpha);
      } else {
        gl.blendFunc(st.blendSrcRgb, st.blendDstRgb);
      }
    }
    if (st.blendEqRgb != null) {
      if (typeof gl.blendEquationSeparate === 'function' && st.blendEqAlpha != null) {
        gl.blendEquationSeparate(st.blendEqRgb, st.blendEqAlpha);
      } else if (typeof gl.blendEquation === 'function') {
        gl.blendEquation(st.blendEqRgb);
      }
    }
    if (st.activeTex != null) {
      gl.activeTexture(st.activeTex);
    }
  }

  function _enterPostPassState(gl) {
    gl.disable(gl.DEPTH_TEST);
    gl.disable(gl.BLEND);
    gl.disable(gl.CULL_FACE);
    gl.disable(gl.SCISSOR_TEST);
    gl.disable(gl.STENCIL_TEST);
    if (typeof gl.blendEquation === 'function') {
      gl.blendEquation(gl.FUNC_ADD);
    }
  }

  function _cacheUniforms(gl, prog, names) {
    const out = {};
    for (const name of names) {
      out[name] = gl.getUniformLocation(prog, name);
    }
    return out;
  }

  function createPostPipeline(gl, width, height) {
    const hasFloat =
      gl.getExtension('EXT_color_buffer_float') ||
      gl.getExtension('EXT_color_buffer_half_float');
    if (!hasFloat) {
      throw new Error('cine.createPostPipeline: WebGL2 缺少 EXT_color_buffer_float / EXT_color_buffer_half_float 扩展');
    }
    gl.getExtension('OES_texture_float_linear');

    const sceneTarget = createHDRTarget(gl, width, height, true);
    const accumTarget = createHDRTarget(gl, width, height, false);

    const downTargets = [];
    const upTargets = [];
    let lw = width;
    let lh = height;
    for (let i = 0; i < BLOOM_LEVELS; i++) {
      lw = Math.max(2, Math.floor(lw / 2));
      lh = Math.max(2, Math.floor(lh / 2));
      downTargets.push(createHDRTarget(gl, lw, lh, false));
      // 升采样从 BLOOM_LEVELS - 2 逐级合并到 0，最底层不需要独立 upTarget（消除死 FBO）
      if (i < BLOOM_LEVELS - 1) {
        upTargets.push(createHDRTarget(gl, lw, lh, false));
      }
    }
    const streakA = createHDRTarget(gl, Math.max(2, width >> 2), Math.max(2, height >> 2), false);
    const streakB = createHDRTarget(gl, Math.max(2, width >> 2), Math.max(2, height >> 2), false);

    const progAccum = ROOT.motionGL.createProgram(gl, FS_QUAD_VS, ACCUM_FS);
    const progPre = ROOT.motionGL.createProgram(gl, FS_QUAD_VS, PREFILTER_FS);
    const progDown = ROOT.motionGL.createProgram(gl, FS_QUAD_VS, DOWN_FS);
    const progUp = ROOT.motionGL.createProgram(gl, FS_QUAD_VS, UP_FS);
    const progStreak = ROOT.motionGL.createProgram(gl, FS_QUAD_VS, STREAK_FS);
    const progFinal = ROOT.motionGL.createProgram(gl, FS_QUAD_VS, FINAL_FS);

    const uAccum = _cacheUniforms(gl, progAccum, ['u_tex', 'u_weight']);
    const uPre = _cacheUniforms(gl, progPre, ['u_tex', 'u_threshold', 'u_knee', 'u_texel']);
    const uDown = _cacheUniforms(gl, progDown, ['u_tex', 'u_texel']);
    const uUp = _cacheUniforms(gl, progUp, ['u_low', 'u_high', 'u_texel', 'u_radius']);
    const uStreak = _cacheUniforms(gl, progStreak, ['u_tex', 'u_texel', 'u_spread']);
    const uFinal = _cacheUniforms(gl, progFinal, [
      'u_scene', 'u_bloom', 'u_streak', 'u_res',
      'u_exposure', 'u_toneMapMix', 'u_bloomStrength', 'u_anamorphic', 'u_anamorphicTint',
      'u_chroma', 'u_vignette', 'u_grain', 'u_contrast', 'u_saturation',
      'u_tintShadows', 'u_tintHighlights', 'u_frame', 'u_flashMix', 'u_flashColor',
    ]);

    const quadAccum = ROOT.motionGL.createFullscreenQuad(gl, progAccum);
    const quadPre = ROOT.motionGL.createFullscreenQuad(gl, progPre);
    const quadDown = ROOT.motionGL.createFullscreenQuad(gl, progDown);
    const quadUp = ROOT.motionGL.createFullscreenQuad(gl, progUp);
    const quadStreak = ROOT.motionGL.createFullscreenQuad(gl, progStreak);
    const quadFinal = ROOT.motionGL.createFullscreenQuad(gl, progFinal);

    function drawWithShutter(t, opts, drawSceneFn) {
      const m = ROOT.MOTION || {};
      const rawSamples =
        opts && opts.shutterSamples !== undefined && opts.shutterSamples !== null
          ? opts.shutterSamples
          : (m.shutterSamples ?? 1);
      const samples = Number.isFinite(rawSamples) ? Math.max(1, Math.round(rawSamples)) : 1;
      const shutterAngle = (opts && opts.shutterAngle != null) ? opts.shutterAngle : DEFAULT_SHUTTER_ANGLE;
      const fps = parseFps(m.fps);
      const dt = 1.0 / fps;
      const span = dt * (shutterAngle / 360.0);

      // 中性零侵入基线：默认零额外滤镜、零暗角、零偏色、原片无损直通（toneMapMix=0.0），
      // 具体光学风格参数全部由场景页按当期真实上下文自由指定。
      const cfg = Object.assign(
        {
          exposure: 1.0,
          toneMapMix: 0.0,
          bloomThreshold: 1.0,
          bloomKnee: 0.5,
          bloomStrength: 0.0,
          bloomRadius: 1.0,
          anamorphic: 0.0,
          anamorphicTint: [1.0, 1.0, 1.0],
          chroma: 0.0,
          vignette: 0.0,
          grain: 0.0,
          contrast: 1.0,
          saturation: 1.0,
          tintShadows: [1.0, 1.0, 1.0],
          tintHighlights: [1.0, 1.0, 1.0],
          flashMix: 0.0,
          flashColor: [1.0, 1.0, 1.0],
          time: t,
        },
        opts || {},
      );

      const saved = _captureGLState(gl);
      try {
        let sourceTex = sceneTarget.tex;
        if (samples === 1) {
          _unbindInternalTextures(gl);
          _restoreGLState(gl, saved);
          gl.bindFramebuffer(gl.FRAMEBUFFER, sceneTarget.fbo);
          gl.viewport(0, 0, width, height);
          drawSceneFn(t, 0, 1);
        } else {
          _enterPostPassState(gl);
          gl.bindFramebuffer(gl.FRAMEBUFFER, accumTarget.fbo);
          gl.viewport(0, 0, width, height);
          gl.clearColor(0, 0, 0, 1);
          gl.clear(gl.COLOR_BUFFER_BIT);

          const weight = 1.0 / samples;
          for (let s = 0; s < samples; s++) {
            const frac = (s + 0.5) / samples - 0.5;
            const ts = Math.max(0.0, t + frac * span);

            // 每次子采样前显式解绑内部 FBO 纹理并恢复调用方 GL 状态，杜绝跨子采样状态泄漏与 TEXTURE0 反馈环路
            _unbindInternalTextures(gl);
            _restoreGLState(gl, saved);
            gl.bindFramebuffer(gl.FRAMEBUFFER, sceneTarget.fbo);
            gl.viewport(0, 0, width, height);
            drawSceneFn(ts, s, samples);

            _enterPostPassState(gl);
            gl.bindFramebuffer(gl.FRAMEBUFFER, accumTarget.fbo);
            gl.viewport(0, 0, width, height);
            gl.enable(gl.BLEND);
            gl.blendFunc(gl.ONE, gl.ONE);
            gl.useProgram(progAccum);
            gl.activeTexture(gl.TEXTURE0);
            gl.bindTexture(gl.TEXTURE_2D, sceneTarget.tex);
            gl.uniform1i(uAccum.u_tex, 0);
            gl.uniform1f(uAccum.u_weight, weight);
            quadAccum.draw();
          }
          sourceTex = accumTarget.tex;
        }

        _enterPostPassState(gl);

        const needBloom = cfg.bloomStrength > 1e-5;
        const needAnamorphic = cfg.anamorphic > 1e-5;

        if (needBloom || needAnamorphic) {
          // 1. 软膝亮部提取
          gl.bindFramebuffer(gl.FRAMEBUFFER, downTargets[0].fbo);
          gl.viewport(0, 0, downTargets[0].w, downTargets[0].h);
          gl.useProgram(progPre);
          gl.activeTexture(gl.TEXTURE0);
          gl.bindTexture(gl.TEXTURE_2D, sourceTex);
          gl.uniform1i(uPre.u_tex, 0);
          gl.uniform1f(uPre.u_threshold, cfg.bloomThreshold);
          gl.uniform1f(uPre.u_knee, cfg.bloomKnee);
          gl.uniform2f(uPre.u_texel, 1.0 / width, 1.0 / height);
          quadPre.draw();

          // 2. 降采样金字塔（仅需 anamorphic 时算到 level 1 即可）
          const downLimit = needBloom ? BLOOM_LEVELS : Math.min(2, BLOOM_LEVELS);
          gl.useProgram(progDown);
          for (let i = 1; i < downLimit; i++) {
            const src = downTargets[i - 1];
            const dst = downTargets[i];
            gl.bindFramebuffer(gl.FRAMEBUFFER, dst.fbo);
            gl.viewport(0, 0, dst.w, dst.h);
            gl.activeTexture(gl.TEXTURE0);
            gl.bindTexture(gl.TEXTURE_2D, src.tex);
            gl.uniform1i(uDown.u_tex, 0);
            gl.uniform2f(uDown.u_texel, 1.0 / src.w, 1.0 / src.h);
            quadDown.draw();
          }
        }

        if (needBloom) {
          // 3. 逐级升采样叠加
          gl.useProgram(progUp);
          let lowTex = downTargets[BLOOM_LEVELS - 1].tex;
          let lowW = downTargets[BLOOM_LEVELS - 1].w;
          let lowH = downTargets[BLOOM_LEVELS - 1].h;
          for (let i = BLOOM_LEVELS - 2; i >= 0; i--) {
            const high = downTargets[i];
            const dst = upTargets[i];
            gl.bindFramebuffer(gl.FRAMEBUFFER, dst.fbo);
            gl.viewport(0, 0, dst.w, dst.h);
            gl.activeTexture(gl.TEXTURE0);
            gl.bindTexture(gl.TEXTURE_2D, lowTex);
            gl.uniform1i(uUp.u_low, 0);
            gl.activeTexture(gl.TEXTURE1);
            gl.bindTexture(gl.TEXTURE_2D, high.tex);
            gl.uniform1i(uUp.u_high, 1);
            gl.uniform2f(uUp.u_texel, 1.0 / lowW, 1.0 / lowH);
            gl.uniform1f(uUp.u_radius, cfg.bloomRadius);
            quadUp.draw();
            lowTex = dst.tex;
            lowW = dst.w;
            lowH = dst.h;
          }
        }

        if (needAnamorphic) {
          // 4. 水平 Anamorphic 光晕（两趟 1/4 分辨率横扫）
          gl.useProgram(progStreak);
          gl.bindFramebuffer(gl.FRAMEBUFFER, streakA.fbo);
          gl.viewport(0, 0, streakA.w, streakA.h);
          gl.activeTexture(gl.TEXTURE0);
          gl.bindTexture(gl.TEXTURE_2D, downTargets[1].tex);
          gl.uniform1i(uStreak.u_tex, 0);
          gl.uniform2f(uStreak.u_texel, 1.0 / streakA.w, 1.0 / streakA.h);
          gl.uniform1f(uStreak.u_spread, 3.2);
          quadStreak.draw();

          gl.bindFramebuffer(gl.FRAMEBUFFER, streakB.fbo);
          gl.viewport(0, 0, streakB.w, streakB.h);
          gl.activeTexture(gl.TEXTURE0);
          gl.bindTexture(gl.TEXTURE_2D, streakA.tex);
          gl.uniform1i(uStreak.u_tex, 0);
          gl.uniform2f(uStreak.u_texel, 1.0 / streakB.w, 1.0 / streakB.h);
          gl.uniform1f(uStreak.u_spread, 7.5);
          quadStreak.draw();
        }

        // 5. 最终合成输出
        gl.bindFramebuffer(gl.FRAMEBUFFER, null);
        gl.viewport(0, 0, width, height);
        gl.useProgram(progFinal);
        gl.activeTexture(gl.TEXTURE0);
        gl.bindTexture(gl.TEXTURE_2D, sourceTex);
        gl.uniform1i(uFinal.u_scene, 0);
        gl.activeTexture(gl.TEXTURE1);
        gl.bindTexture(gl.TEXTURE_2D, upTargets[0].tex);
        gl.uniform1i(uFinal.u_bloom, 1);
        gl.activeTexture(gl.TEXTURE2);
        gl.bindTexture(gl.TEXTURE_2D, streakB.tex);
        gl.uniform1i(uFinal.u_streak, 2);
        gl.uniform2f(uFinal.u_res, width, height);
        gl.uniform1f(uFinal.u_exposure, cfg.exposure);
        gl.uniform1f(uFinal.u_toneMapMix, cfg.toneMapMix);
        gl.uniform1f(uFinal.u_bloomStrength, cfg.bloomStrength);
        gl.uniform1f(uFinal.u_anamorphic, cfg.anamorphic);
        gl.uniform3fv(uFinal.u_anamorphicTint, cfg.anamorphicTint);
        gl.uniform1f(uFinal.u_chroma, cfg.chroma);
        gl.uniform1f(uFinal.u_vignette, cfg.vignette);
        gl.uniform1f(uFinal.u_grain, cfg.grain);
        gl.uniform1f(uFinal.u_contrast, cfg.contrast);
        gl.uniform1f(uFinal.u_saturation, cfg.saturation);
        gl.uniform3fv(uFinal.u_tintShadows, cfg.tintShadows);
        gl.uniform3fv(uFinal.u_tintHighlights, cfg.tintHighlights);
        gl.uniform1f(uFinal.u_frame, Math.round(cfg.time * fps));
        gl.uniform1f(uFinal.u_flashMix, cfg.flashMix);
        gl.uniform3fv(uFinal.u_flashColor, cfg.flashColor);
        quadFinal.draw();
      } finally {
        _unbindInternalTextures(gl);
        _restoreGLState(gl, saved);
      }
    }

    function dispose() {
      sceneTarget.dispose();
      accumTarget.dispose();
      for (const tgt of downTargets) tgt.dispose();
      for (const tgt of upTargets) tgt.dispose();
      streakA.dispose();
      streakB.dispose();
      for (const prog of [progAccum, progPre, progDown, progUp, progStreak, progFinal]) {
        gl.deleteProgram(prog);
      }
      for (const q of [quadAccum, quadPre, quadDown, quadUp, quadStreak, quadFinal]) {
        if (q && q.vao && typeof gl.deleteVertexArray === 'function') {
          gl.deleteVertexArray(q.vao);
        }
        if (q && q.buffer && typeof gl.deleteBuffer === 'function') {
          gl.deleteBuffer(q.buffer);
        }
      }
    }

    return {
      sceneTarget,
      drawWithShutter,
      dispose,
    };
  }

  ROOT.cine = {
    BLOOM_LEVELS,
    DEFAULT_SHUTTER_ANGLE,
    MAX_ANISO,
    FS_QUAD_VS,
    parseFps,
    invertMat4,
    createHDRTarget,
    createTexture,
    loadImage,
    createSlabMesh,
    createPostPipeline,
  };
})();
