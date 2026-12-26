"""Procedural 3D seamless cubemap textures for unwashed vs washed Kitchen V3 fruits.

Generates deterministic OpenGL cubemap textures (height = 6 * width) directly in
continuous 3D surface coordinates so spheres, multi-capsule bananas, and convex-hull
pears render without UV seams or mesh texcoord dependencies. Physics is unchanged.
"""
from __future__ import annotations

import functools
import mujoco
import numpy as np

FRUIT_TEXTURE_VERSION = "procedural_wash_textures_v1"
CUBE_WIDTH = 96

BANANA_SEGMENTS = (
    ([-0.070, -0.015, 0.000], [-0.025, 0.000, 0.005]),
    ([-0.025, 0.000, 0.005], [0.025, 0.000, 0.005]),
    ([0.025, 0.000, 0.005], [0.070, -0.015, 0.000]),
)
BANANA_RADIUS = 0.017

FRUIT_GEOM_MATERIALS = {
    "apple_collision": ("fruit_apple_unwashed", "fruit_apple_washed"),
    "apple_foot": ("fruit_apple_unwashed", "fruit_apple_washed"),
    "banana_0": ("fruit_banana_0_unwashed", "fruit_banana_0_washed"),
    "banana_1": ("fruit_banana_1_unwashed", "fruit_banana_1_washed"),
    "banana_2": ("fruit_banana_2_unwashed", "fruit_banana_2_washed"),
    "pear_collision": ("fruit_pear_unwashed", "fruit_pear_washed"),
    "pear_foot": ("fruit_pear_unwashed", "fruit_pear_washed"),
    "tomato_collision": ("fruit_tomato_unwashed", "fruit_tomato_washed"),
    "tomato_foot": ("fruit_tomato_unwashed", "fruit_tomato_washed"),
}


def _smoothstep(edge0: float | np.ndarray, edge1: float | np.ndarray, x: np.ndarray) -> np.ndarray:
    span = np.asarray(edge1 - edge0, dtype=np.float64)
    safe_span = np.where(np.abs(span) < 1e-8, 1e-8, span)
    t = np.clip((x - edge0) / safe_span, 0.0, 1.0)
    return t * t * (3.0 - 2.0 * t)


def _lerp(a: np.ndarray, b: np.ndarray, t: np.ndarray) -> np.ndarray:
    return a * (1.0 - t[..., None]) + b * t[..., None]


@functools.lru_cache(maxsize=2)
def _cubemap_directions(width: int = CUBE_WIDTH) -> np.ndarray:
    """Exact OpenGL/MuJoCo 6-face cubemap unit directions (6*W, W, 3) in geom-local space."""
    s = (2.0 * (np.arange(width, dtype=np.float64)[:, None] + 0.5) / width) - 1.0
    t = (2.0 * (np.arange(width, dtype=np.float64)[None, :] + 0.5) / width) - 1.0
    one = np.ones((width, width), dtype=np.float64)
    faces = (
        (one, -s, -t),   # +X
        (-one, -s, t),   # -X
        (t, one, s),     # +Y
        (t, -one, -s),   # -Y
        (t, -s, one),    # +Z
        (-t, -s, -one),  # -Z
    )
    out = []
    for vx, vy, vz in faces:
        inv = 1.0 / np.sqrt(vx * vx + vy * vy + vz * vz)
        out.append(np.stack((vx * inv, vy * inv, vz * inv), axis=-1))
    return np.concatenate(out, axis=0)


def _fbm3(pts: np.ndarray, seed: int, freqs: tuple[float, ...] = (2.4, 5.6, 12.5)) -> np.ndarray:
    """Isotropic C-infinity 3D multi-octave wave noise in [-1, 1] with zero seam artifacts."""
    rng = np.random.default_rng(seed)
    flat = pts.reshape(-1, 3)
    acc = np.zeros(flat.shape[0], dtype=np.float64)
    weight_sum = 0.0
    amp = 1.0
    for freq in freqs:
        dirs = rng.normal(size=(3, 10))
        dirs /= np.linalg.norm(dirs, axis=0, keepdims=True) + 1e-12
        phases = rng.uniform(0.0, 2.0 * np.pi, size=(1, 10))
        acc += amp * np.cos(flat @ (dirs * freq) + phases).mean(axis=1) * 1.45
        weight_sum += amp
        amp *= 0.52
    return np.clip(acc / max(weight_sum, 1e-8), -1.0, 1.0).reshape(pts.shape[:-1])


def _apply_unwashed_soil_and_bloom(clean_rgb: np.ndarray, pts: np.ndarray, seed: int,
                                   scale: float = 1.0) -> np.ndarray:
    """Overlay natural dusty orchard wax bloom and patchy soil smudges while keeping fruit identity clear."""
    p = pts * scale
    chalk_bloom = np.array([178.0, 170.0, 158.0])
    lum = 0.299 * clean_rgb[..., 0] + 0.587 * clean_rgb[..., 1] + 0.114 * clean_rgb[..., 2]
    desat = _lerp(clean_rgb, np.stack((lum, lum, lum), axis=-1), np.full(lum.shape, 0.18))
    dusty_film = 0.14 + 0.14 * _smoothstep(-0.2, 0.55, _fbm3(p, seed + 101, (2.2, 5.0)))
    rgb = _lerp(desat * 0.90, chalk_bloom, dusty_film)

    # Irregular patchy farm-soil smudges (~25-30% area) so the underlying red/yellow peel remains unmistakable.
    blotch_raw = 0.62 * _fbm3(p, seed + 202, (2.4, 5.2)) + 0.38 * _fbm3(p, seed + 303, (9.5, 18.0))
    mud_outer = _smoothstep(0.20, 0.44, blotch_raw)
    mud_core = _smoothstep(0.36, 0.58, blotch_raw)
    tan_dust = np.array([128.0, 108.0, 80.0])
    dark_loam = np.array([78.0, 58.0, 38.0])
    rgb = _lerp(rgb, tan_dust, mud_outer * 0.62)
    rgb = _lerp(rgb, dark_loam, mud_core * 0.78)
    return rgb


def _add_washed_dew_glints(rgb: np.ndarray, dirs: np.ndarray, pts: np.ndarray, seed: int) -> np.ndarray:
    """Bake subtle crisp micro-water-droplet highlights onto freshly washed fruit skin."""
    upper = _smoothstep(-0.25, 0.45, dirs[..., 2])
    micro = _fbm3(pts, seed + 707, (18.0, 31.0))
    beads = _smoothstep(0.56, 0.76, micro) * upper
    wet_sheen = _smoothstep(0.35, 0.85, dirs[..., 2]) * 0.08
    out = _lerp(rgb, np.array([255.0, 252.0, 246.0]), wet_sheen)
    return _lerp(out, np.array([252.0, 255.0, 255.0]), beads * 0.55)


def _apple_textures(dirs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    nx, ny, nz = dirs[..., 0], dirs[..., 1], dirs[..., 2]
    r_xy = np.sqrt(np.maximum(nx * nx + ny * ny, 1e-10))
    theta = np.arctan2(ny, nx)

    low = _fbm3(dirs, 11, (1.8, 3.6))
    mid = _fbm3(dirs, 17, (5.5, 11.0))
    speck = _fbm3(dirs, 23, (22.0, 36.0))

    # Honeycrisp / Gala bi-color blush + longitudinal meridional striations.
    deep_ruby = np.array([172.0, 14.0, 16.0])
    vivid_crimson = np.array([224.0, 28.0, 22.0])
    coral_red = np.array([242.0, 74.0, 32.0])
    golden_blush = np.array([248.0, 194.0, 56.0])

    cheek = _smoothstep(0.18, 0.74, 0.52 * nx + 0.38 * ny + 0.32 * low)
    base = _lerp(vivid_crimson, coral_red, _smoothstep(0.05, 0.45, cheek))
    base = _lerp(base, golden_blush, _smoothstep(0.42, 0.88, cheek) * 0.82)

    warp_theta = theta + 0.22 * low + 0.10 * mid
    stripes = 0.55 * np.sin(19.0 * warp_theta) + 0.45 * np.sin(33.0 * warp_theta + 1.1)
    stripe_mask = _smoothstep(-0.2, 0.65, stripes) * (r_xy ** 0.85)
    clean = _lerp(base, deep_ruby, stripe_mask * 0.46)

    # Cream lenticel speckles across the apple peel.
    lenticels = _smoothstep(0.60, 0.78, speck) * (1.0 - _smoothstep(0.78, 0.95, np.abs(nz)))
    clean = _lerp(clean, np.array([250.0, 228.0, 142.0]), lenticels * 0.55)

    # Russet olive-brown top stem basin (+Z) and dark bottom calyx (-Z).
    stem_basin = _smoothstep(0.80, 0.97, nz + 0.03 * mid)
    clean = _lerp(clean, np.array([112.0, 108.0, 44.0]), _smoothstep(0.76, 0.90, nz) * 0.65)
    clean = _lerp(clean, np.array([56.0, 40.0, 22.0]), stem_basin * 0.90)
    calyx = _smoothstep(0.86, 0.98, -nz + 0.02 * mid)
    clean = _lerp(clean, np.array([48.0, 34.0, 20.0]), calyx * 0.88)

    unwashed = _apply_unwashed_soil_and_bloom(clean, dirs, seed=110)
    washed = _add_washed_dew_glints(clean * 1.05, dirs, dirs, seed=110)
    return (np.clip(unwashed, 0, 255).astype(np.uint8),
            np.clip(washed, 0, 255).astype(np.uint8))


def _banana_capsule_body_points(dirs: np.ndarray, seg_idx: int) -> tuple[np.ndarray, np.ndarray]:
    """Invert cubemap direction on capsule seg_idx to exact 3D points in banana body space."""
    a, b = (np.asarray(p, dtype=np.float64) for p in BANANA_SEGMENTS[seg_idx])
    pos = 0.5 * (a + b)
    delta = a - b
    half_len = 0.5 * float(np.linalg.norm(delta))
    quat = np.zeros(4, dtype=np.float64)
    mujoco.mju_quatZ2Vec(quat, delta)
    rmat = np.zeros(9, dtype=np.float64)
    mujoco.mju_quat2Mat(rmat, quat)
    rmat = rmat.reshape(3, 3)

    nx, ny, nz = dirs[..., 0], dirs[..., 1], dirs[..., 2]
    n_xy = np.sqrt(np.maximum(nx * nx + ny * ny, 1e-12))
    r = BANANA_RADIUS
    # Ray t * dirs intersection with capsule of radius r and half-length half_len along local Z.
    t_cyl = r / n_xy
    z_cyl = t_cyl * nz
    sign_z = np.where(nz >= 0.0, 1.0, -1.0)
    b_cap = sign_z * half_len * nz
    disc = np.maximum(b_cap * b_cap - (half_len * half_len - r * r), 0.0)
    t_cap = b_cap + np.sqrt(disc)
    t_ray = np.where(np.abs(z_cyl) <= half_len, t_cyl, t_cap)
    p_local = dirs * t_ray[..., None]
    p_body = p_local @ rmat.T + pos
    n_body = dirs @ rmat.T
    return p_body, n_body


def _banana_segment_textures(dirs: np.ndarray, seg_idx: int) -> tuple[np.ndarray, np.ndarray]:
    p_body, n_body = _banana_capsule_body_points(dirs, seg_idx)
    bx, by, bz = p_body[..., 0], p_body[..., 1], p_body[..., 2]

    # Piecewise-smooth banana arch centerline (y_c(x), z_c(x)) for pentagonal cross-section.
    t_arc = np.clip(np.abs(bx) / 0.070, 0.0, 1.3)
    y_c = -0.015 * np.maximum(t_arc - 0.35, 0.0) / 0.65
    z_c = 0.005 - 0.005 * np.maximum(t_arc - 0.35, 0.0) / 0.65
    psi = np.arctan2(bz - z_c, by - y_c)

    p_scaled = p_body * 18.0
    low = _fbm3(p_scaled, 31, (1.5, 3.2))
    freck = _fbm3(p_scaled, 37, (11.0, 21.0))

    ripe_yellow = np.array([248.0, 212.0, 34.0])
    sunny_gold = np.array([254.0, 226.0, 62.0])
    ridge_ochre = np.array([214.0, 174.0, 24.0])
    stem_green = np.array([164.0, 188.0, 44.0])
    woody_stem = np.array([76.0, 54.0, 26.0])
    blossom_tip = np.array([48.0, 30.0, 16.0])

    # 5 characteristic Cavendish longitudinal facets & raised ribs.
    facet = 0.5 + 0.5 * np.cos(5.0 * psi + 0.35)
    rib = np.maximum(np.cos(5.0 * psi + 0.35), 0.0) ** 4
    clean = _lerp(ripe_yellow, sunny_gold, (1.0 - facet) * 0.55 + 0.20 * _smoothstep(-0.4, 0.6, low))
    clean = _lerp(clean, ridge_ochre, rib * 0.68)

    # Fine longitudinal peel fiber lines along bx.
    fibers = 0.5 + 0.5 * np.sin(42.0 * psi + 1.5 * low)
    clean = _lerp(clean, np.array([232.0, 192.0, 28.0]), fibers * 0.12)

    # Subtle natural ripe sugar flecks.
    flecks = _smoothstep(0.63, 0.80, freck) * _smoothstep(-0.058, -0.035, bx) * _smoothstep(0.062, 0.040, bx)
    clean = _lerp(clean, np.array([138.0, 88.0, 24.0]), flecks * 0.62)

    # Left stem neck chartreuse tint + woody brown stem cut; right dark blossom tip.
    neck_green = _smoothstep(0.050, 0.068, -(bx + 0.0025 * low))
    stem_cut = _smoothstep(0.072, 0.081, -(bx + 0.0018 * low))
    tip_dark = _smoothstep(0.071, 0.081, bx + 0.0018 * low)
    clean = _lerp(clean, stem_green, neck_green * 0.62)
    clean = _lerp(clean, woody_stem, stem_cut * 0.94)
    clean = _lerp(clean, blossom_tip, tip_dark * 0.95)

    unwashed = _apply_unwashed_soil_and_bloom(clean, p_scaled * 0.55, seed=220)
    washed = _add_washed_dew_glints(clean * 1.03, n_body, p_scaled * 0.7, seed=220)
    return (np.clip(unwashed, 0, 255).astype(np.uint8),
            np.clip(washed, 0, 255).astype(np.uint8))


def _pear_textures(dirs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    nx, ny, nz = dirs[..., 0], dirs[..., 1], dirs[..., 2]
    low = _fbm3(dirs, 41, (1.9, 4.0))
    speck = _fbm3(dirs, 47, (19.0, 34.0))

    pear_green = np.array([182.0, 204.0, 44.0])
    golden_pear = np.array([218.0, 208.0, 58.0])
    rosy_blush = np.array([228.0, 138.0, 54.0])
    russet = np.array([138.0, 106.0, 44.0])

    clean = _lerp(pear_green, golden_pear, _smoothstep(-0.35, 0.55, low) * 0.65)
    blush = _smoothstep(0.28, 0.78, 0.55 * nx - 0.35 * ny - 0.15 * nz + 0.25 * low)
    clean = _lerp(clean, rosy_blush, blush * 0.52)

    # Classic Anjou/Bartlett fine russet freckles + russet top apex & bottom calyx.
    dots = _smoothstep(0.42, 0.72, speck)
    clean = _lerp(clean, russet, dots * 0.42)
    clean = _lerp(clean, russet * 0.78, _smoothstep(0.76, 0.95, nz + 0.04 * low) * 0.75)
    clean = _lerp(clean, np.array([58.0, 44.0, 24.0]), _smoothstep(0.86, 0.98, -nz) * 0.85)

    unwashed = _apply_unwashed_soil_and_bloom(clean, dirs, seed=330)
    washed = _add_washed_dew_glints(clean * 1.04, dirs, dirs, seed=330)
    return (np.clip(unwashed, 0, 255).astype(np.uint8),
            np.clip(washed, 0, 255).astype(np.uint8))


def _tomato_textures(dirs: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    nx, ny, nz = dirs[..., 0], dirs[..., 1], dirs[..., 2]
    theta = np.arctan2(ny, nx)
    low = _fbm3(dirs, 53, (2.0, 4.5))

    scarlet = np.array([228.0, 32.0, 18.0])
    deep_red = np.array([178.0, 18.0, 14.0])
    warm_orange_red = np.array([242.0, 68.0, 24.0])
    sepal_green = np.array([42.0, 112.0, 32.0])

    # Subtle 6-lobed vine-ripened tomato rib shading + green star crown at +Z.
    lobes = 0.5 + 0.5 * np.cos(6.0 * theta + 0.25 * low)
    clean = _lerp(scarlet, warm_orange_red, _smoothstep(0.3, 0.8, nz + 0.2 * low) * 0.35)
    clean = _lerp(clean, deep_red, lobes * 0.24 * (1.0 - np.abs(nz)))

    star_reach = 0.84 - 0.08 * np.maximum(np.cos(5.0 * theta), 0.0) ** 2
    crown = _smoothstep(star_reach, star_reach + 0.07, nz + 0.015 * low)
    clean = _lerp(clean, sepal_green, crown * 0.92)
    clean = _lerp(clean, np.array([72.0, 48.0, 28.0]), _smoothstep(0.92, 0.99, -nz) * 0.60)

    unwashed = _apply_unwashed_soil_and_bloom(clean, dirs, seed=440)
    washed = _add_washed_dew_glints(clean * 1.04, dirs, dirs, seed=440)
    return (np.clip(unwashed, 0, 255).astype(np.uint8),
            np.clip(washed, 0, 255).astype(np.uint8))


@functools.lru_cache(maxsize=2)
def build_fruit_texture_atlas(width: int = CUBE_WIDTH) -> dict[str, bytes]:
    """Synthesize and cache deterministic RGB byte buffers for all unwashed/washed fruit cubemaps."""
    dirs = _cubemap_directions(width)
    apple_u, apple_w = _apple_textures(dirs)
    pear_u, pear_w = _pear_textures(dirs)
    tomato_u, tomato_w = _tomato_textures(dirs)
    atlas = {
        "tex_fruit_apple_unwashed": apple_u.tobytes(),
        "tex_fruit_apple_washed": apple_w.tobytes(),
        "tex_fruit_pear_unwashed": pear_u.tobytes(),
        "tex_fruit_pear_washed": pear_w.tobytes(),
        "tex_fruit_tomato_unwashed": tomato_u.tobytes(),
        "tex_fruit_tomato_washed": tomato_w.tobytes(),
    }
    for idx in (0, 1, 2):
        bu, bw = _banana_segment_textures(dirs, idx)
        atlas[f"tex_fruit_banana_{idx}_unwashed"] = bu.tobytes()
        atlas[f"tex_fruit_banana_{idx}_washed"] = bw.tobytes()
    return atlas


def apply_fruit_textures(spec, width: int = CUBE_WIDTH) -> None:
    """Attach unwashed & washed procedural cubemap materials to MjSpec; default geoms to unwashed."""
    atlas = build_fruit_texture_atlas(width)
    for tex_name, payload in atlas.items():
        tex = spec.add_texture(
            name=tex_name,
            type=mujoco.mjtTexture.mjTEXTURE_CUBE,
            width=width,
            height=6 * width,
        )
        tex.data = payload
        mat_name = tex_name.removeprefix("tex_")
        mat = spec.add_material(name=mat_name)
        mat.textures[mujoco.mjtTextureRole.mjTEXROLE_RGB] = tex_name
        if mat_name.endswith("_washed"):
            mat.specular = 0.86
            mat.shininess = 0.86
        else:
            mat.specular = 0.04
            mat.shininess = 0.10

    for geom_name, (unwashed_mat, _) in FRUIT_GEOM_MATERIALS.items():
        geom = spec.geom(geom_name)
        if geom is not None:
            geom.material = unwashed_mat
            geom.rgba = [1.0, 1.0, 1.0, 1.0]
