// Read the MIT-licensed upstream GLSL as data, never as executable input.
// https://github.com/bloc97/Anime4K/tree/master/glsl/Upscale%2BDenoise
const fs = require('node:fs'), path = require('node:path');
const source = path.join(__dirname, '../vendor/Anime4K_Upscale_Denoise_CNN_x2_S.glsl');
function weights(build) {
  const shader = fs.readFileSync(source, 'utf8');
  const layers = shader.split('vec4 hook() {').slice(1,5);
  const values = [];
  for (const [layer, text] of layers.entries()) {
    const kernels = [...text.matchAll(/mat4\(([^)]+)\) \* go_(\d)\(([-.\d]+), ([-.\d]+)\)/g)];
    if (kernels.length !== (layer ? 18 : 9)) throw Error('Unexpected CNN layer');
    for (const [i, [, matrix, sign, x, y]] of kernels.entries()) {
      const columnMajor = matrix.split(',').map(Number);
      if (+sign !== Math.floor(i/9) || +x !== Math.floor(i%9/3)-1 || +y !== i%3-1 || columnMajor.length !== 16)
        throw Error('Unexpected CNN tap');
      values.push(...columnMajor);
    }
    const bias = text.match(/result \+= vec4\(([^)]+)\);/)[1].split(',').map(Number);
    values.push(...bias);
  }
  if (values.length !== 1024 || !values.every(Number.isFinite)) throw Error('Invalid CNN parameters');
  fs.writeFileSync(path.join(build, 'spine_weights.inc'), values.map(v => v.toExponential(9) + 'f').join(',\n'));
}
module.exports = { weights, source };
