// CPU implementation for offline atlas conversion. The generated weights
// come from bloc97's Anime4K v3.2 Upscale+Denoise S (see vendor and licenses).
#include <algorithm>
#include <cmath>
#include <cstdint>
#include <immintrin.h>
#include <vector>

namespace {
alignas(16) constexpr float weights[] = {
#include "spine_weights.inc"
};
struct Pixel { float r, g, b, a; };
struct Feature { __m128 v; };
using Plane = std::vector<Feature>;

// Each GLSL mat4 is column-major. Keep all four output channels together.
inline __m128 tap(__m128 sum, __m128 v, const float *w) {
    sum = _mm_add_ps(sum, _mm_mul_ps(_mm_shuffle_ps(v,v,0x00), _mm_load_ps(w)));
    sum = _mm_add_ps(sum, _mm_mul_ps(_mm_shuffle_ps(v,v,0x55), _mm_load_ps(w+4)));
    sum = _mm_add_ps(sum, _mm_mul_ps(_mm_shuffle_ps(v,v,0xaa), _mm_load_ps(w+8)));
    return _mm_add_ps(sum, _mm_mul_ps(_mm_shuffle_ps(v,v,0xff), _mm_load_ps(w+12)));
}

void infer(const std::vector<Pixel>& p, int w, int h, bool white, Plane& src, Plane& dst) {
    for (size_t i=0; i<p.size(); ++i) {
        const auto& c = p[i];
        float bg = white ? 1.f - c.a : 0.f;
        src[i].v = _mm_set_ps(0.f, c.b+bg, c.g+bg, c.r+bg);
    }
    const float* kernel = weights;
    for (int layer=0; layer<4; ++layer) {
        const auto* bias = kernel + (layer ? 288 : 144);
        for (int y=0; y<h; ++y) {
            const int row[] = {std::max(0,y-1)*w, y*w, std::min(y+1,h-1)*w};
            for (int x=0; x<w; ++x) {
                auto sum = _mm_load_ps(bias);
                auto zero = _mm_setzero_ps();
                const float* m = kernel;
                for (int dx=-1; dx<=1; ++dx) {
                    const int col = std::clamp(x+dx,0,w-1);
                    for (int j=0; j<3; ++j, m+=16) {
                        auto v = src[row[j]+col].v;
                        if (layer) {
                            sum = tap(sum, _mm_max_ps(zero,v), m);
                            sum = tap(sum, _mm_max_ps(zero,_mm_sub_ps(zero,v)), m+144);
                        } else sum = tap(sum,v,m);
                    }
                }
                dst[y*w+x].v = sum;
            }
        }
        kernel = bias+4;
        src.swap(dst);
    }
}

uint8_t byte(float v) { return uint8_t(std::clamp(v,0.f,1.f)*255.f + .5f); }
float luminance(const Pixel& c) { return .299f*c.r+.587f*c.g+.114f*c.b; }

// Small isolated chroma errors in block-compressed flat fills. Keep luminance,
// silhouettes, strong colour boundaries and translucent effects unchanged.
void cleanChroma(std::vector<Pixel>& p, int w, int h) {
    const auto ref = p;
    for (int y=1; y<h-1; ++y) for (int x=1; x<w-1; ++x) {
        Pixel& c = p[y*w+x];
        if (c.a < .99f) continue;
        const float l = luminance(c);
        float dr=0, dg=0, db=0;
        int count=0;
        for (int j=-1; j<=1; ++j) for (int i=-1; i<=1; ++i) {
            const auto& n = ref[(y+j)*w+x+i];
            float dl = luminance(n)-l;
            if (n.a < .99f || std::abs(dl) > .06f ||
                std::max({std::abs(n.r-c.r-dl),std::abs(n.g-c.g-dl),std::abs(n.b-c.b-dl)}) > .09f) continue;
            dr += n.r-c.r-dl; dg += n.g-c.g-dl; db += n.b-c.b-dl;
            ++count;
        }
        if (count >= 5) {
            c.r += .75f*dr/count; c.g += .75f*dg/count; c.b += .75f*db/count;
        }
    }
}
} // namespace

extern "C" __declspec(dllexport) int scale_page(const uint8_t* in, uint8_t* out, int w, int h, int pma) noexcept {
    if (!in || !out || w<1 || h<1 || w>768 || h>768) return 0;
    try {
        const int count = w*h;
        std::vector<Pixel> p(count);
        for (int i=0; i<count; ++i) {
            const auto* s = in+4*i;
            const float a = s[3]/255.f, factor = (pma ? 1.f : a)/255.f;
            p[i] = {std::min(a,s[0]*factor),std::min(a,s[1]*factor),std::min(a,s[2]*factor),a};
        }
        cleanChroma(p,w,h);
        // The original model predicts a luminance residual for opaque RGB.
        // Run it against black and white. Subtract the two predictions to
        // recover coverage; never apply the luma correction directly to alpha.
        Plane black(count), white(count), temp(count);
        infer(p,w,h,false,black,temp);
        infer(p,w,h,true,white,temp);
        for (int y=0; y<h; ++y) for (int x=0; x<w; ++x) {
            const int pos = y*w+x;
            float dark[4], light[4];
            _mm_storeu_ps(dark,black[pos].v);
            _mm_storeu_ps(light,white[pos].v);
            for (int sub=0; sub<4; ++sub) {
                const int xx = std::clamp(x+2*(sub&1)-1,0,w-1);
                const int yy = std::clamp(y+2*(sub>>1)-1,0,h-1);
                const Pixel q[] = {p[pos], p[y*w+xx], p[yy*w+x], p[yy*w+xx]};
                constexpr float k[] = {9.f/16,3.f/16,3.f/16,1.f/16};
                float lo=1.f, hi=0.f, lmin=1.f, lmax=0.f;
                Pixel c{};
                for (int j=0; j<4; ++j) {
                    const auto& t=q[j];
                    lo=std::min(lo,t.a); hi=std::max(hi,t.a);
                    c.r+=t.r*k[j]; c.g+=t.g*k[j]; c.b+=t.b*k[j]; c.a+=t.a*k[j];
                    lmin=std::min(lmin,luminance(t)); lmax=std::max(lmax,luminance(t));
                }
                auto* dest = out + 4*((2*y+(sub>>1))*2*w+2*x+(sub&1));
                const float a = std::clamp(c.a + dark[sub]-light[sub],lo,hi);
                dest[3]=byte(a);
                if (dest[3]==0 || c.a==0.f) {
                    dest[0]=dest[1]=dest[2]=0;
                    continue;
                }
                // At a joint keep the underlying straight colour exactly.
                // Elsewhere use one bounded luma change, not RGB sharpening.
                float shift=0.f;
                if (lo >= .995f) {
                    const float l = luminance(c);
                    shift = std::clamp(dark[sub],lmin-l,lmax-l);
                }
                const float scale = (pma ? a : 1.f)/c.a;
                for (auto v : {c.r,c.g,c.b}) *dest++ = byte(std::min(c.a,v+shift)*scale);
            }
        }
        return 1;
    } catch (...) { return 0; }
}
