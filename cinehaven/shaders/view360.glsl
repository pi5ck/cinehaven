// CineHaven 360° view (same shader as Orbit 360) – drawn on the graphics chip (mpv user shader).
// The settings below are filled in by sphere.py every time the view moves.
//
// INPUT  0 = dual fisheye from a 360° camera (back lens left, front lens right, as in .insv)
//        1 = equirectangular (an already stitched 360° video)
// OUTPUT 0 = normal camera view   1 = tiny planet (stereographic)   2 = whole panorama

//!HOOK MAIN
//!BIND HOOKED
//!WIDTH 2560
//!HEIGHT 1280
//!DESC Orbit 360 view
/*SETTINGS*/
const float PI = 3.14159265358979;

vec3 turn(vec3 d) {
    float cp = cos(radians(PITCH)), sp = sin(radians(PITCH));      // look up / down
    d = vec3(d.x, d.y * cp - d.z * sp, d.y * sp + d.z * cp);
    float cr = cos(radians(ROLL)), sr = sin(radians(ROLL));        // level the horizon
    d = vec3(d.x * cr - d.y * sr, d.x * sr + d.y * cr, d.z);
    float cy = cos(radians(YAW)), sy = sin(radians(YAW));          // look left / right
    return vec3(d.x * cy + d.z * sy, d.y, -d.x * sy + d.z * cy);
}

// pixel position (-1..1, y down) -> direction in the scene (x right, y down, z ahead)
vec3 ray(vec2 p) {
    if (OUTPUT == 2) {                                             // whole panorama
        float lon = p.x * PI, lat = p.y * PI * 0.5;
        return vec3(cos(lat) * sin(lon), sin(lat), cos(lat) * cos(lon));
    }
    if (OUTPUT == 1) {                                             // tiny planet
        float k = 2.0 * tan(radians(HFOV) * 0.25);
        vec2 q = p * vec2(k, k / ASPECT);
        float r = length(q);
        float t = 2.0 * atan(r * 0.5);
        vec2 dir = r > 1e-6 ? q / r : vec2(0.0);
        return turn(vec3(sin(t) * dir, cos(t)));
    }
    float tx = tan(radians(HFOV) * 0.5);                           // normal view
    return turn(normalize(vec3(p.x * tx, p.y * tx / ASPECT, 1.0)));
}

// one lens: front (z > 0) is the right half, back is the left half, mirrored
vec4 lens(vec3 d, bool front, out float ok) {
    float z = front ? d.z : -d.z;
    float r = acos(clamp(z, -1.0, 1.0)) / radians(LENS_FOV * 0.5);
    ok = r <= 1.0 ? 1.0 : 0.0;
    float h = length(d.xy);
    vec2 dir = h > 1e-6 ? d.xy / h : vec2(0.0);
    float u = 0.5 + 0.5 * r * dir.x;
    float v = 0.5 + 0.5 * r * dir.y;
    vec2 uv = front ? vec2(0.5 + 0.5 * u, v) : vec2(0.5 * (1.0 - u), v);
    return HOOKED_tex(uv);
}

vec4 hook() {
    vec2 p = HOOKED_pos * 2.0 - 1.0;
    vec3 d = ray(p);
    if (INPUT == 1)
        return HOOKED_tex(vec2(0.5 + atan(d.x, d.z) / (2.0 * PI),
                               0.5 + asin(clamp(d.y, -1.0, 1.0)) / PI));
    // dual fisheye: blend the two lenses where they overlap, so the seam doesn't show
    float okf, okb;
    vec4 f = lens(d, true, okf);
    vec4 b = lens(d, false, okb);
    float w = smoothstep(-BLEND, BLEND, d.z);
    w = okb < 0.5 ? 1.0 : (okf < 0.5 ? 0.0 : w);
    return mix(b, f, w);
}
