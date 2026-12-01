// 仅在更新样式时运行，项目根目录执行 npm ci --prefix scripts/frontend-assets 后再运行 npm run build --prefix scripts/frontend-assets。
const fs = require('node:fs');
const path = require('node:path');
const { execFileSync } = require('node:child_process');

const output = path.resolve(__dirname, '../../frontend/assets');
const icons = path.dirname(require.resolve('@fortawesome/fontawesome-free/package.json'));
const tailwind = path.dirname(require.resolve('tailwindcss/package.json'));
fs.mkdirSync(output, { recursive: true });
execFileSync(process.execPath, [
  path.join(tailwind, 'lib/cli.js'), '--config', path.join(__dirname, 'tailwind.config.cjs'),
  '--input', '-', '--output', path.join(output, 'mediaflow.css'), '--minify'
], {
  input: '@tailwind base;\n@tailwind components;\n@tailwind utilities;\n',
  stdio: ['pipe', 'inherit', 'inherit']
});

// 只打包页面实际使用的 solid、regular 两种字型。现代浏览器均使用 WOFF2。
const iconCss = ['fontawesome', 'solid', 'regular']
  .map(name => fs.readFileSync(path.join(icons, 'css', name + '.min.css'), 'utf8'))
  .join('\n')
  .replaceAll('../webfonts/', './')
  .replace(/,url\([^)]*\.ttf\) format\("truetype"\)/g, '');
for (const match of iconCss.matchAll(/url\(([^)]+)\)/g)) {
  const file = match[1].replace(/^\.\//, '');
  if (!/^fa-(solid-900|regular-400)\.woff2$/.test(file)) {
    throw new Error('无法识别图标样式中的字体引用 ' + file);
  }
  fs.copyFileSync(path.join(icons, 'webfonts', file), path.join(output, file));
}
fs.writeFileSync(path.join(output, 'icons.css'), iconCss + '\n', 'utf8');
fs.copyFileSync(path.join(icons, 'LICENSE.txt'), path.join(output, 'LICENSE-fontawesome.txt'));
fs.copyFileSync(path.join(tailwind, 'LICENSE'), path.join(output, 'LICENSE-tailwind.txt'));
