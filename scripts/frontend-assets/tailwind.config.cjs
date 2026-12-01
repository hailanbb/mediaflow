const fs = require('node:fs');
const path = require('node:path');

const entry = path.resolve(__dirname, '../../frontend/index.html');
const html = fs.readFileSync(entry, 'utf8');
// 两个模板变量由卡片的状态和业务类别决定，补全运行时拼装的颜色类。
const palettes = { accentColor: ['amber', 'emerald'], badgeColor: ['emerald', 'amber', 'rose', 'blue'] };
const dynamicClasses = new Set();
for (const match of html.matchAll(/[\w:/-]*\$\{(accentColor|badgeColor)\}[\w./-]*/g)) {
  for (const color of palettes[match[1]]) {
    dynamicClasses.add(match[0].replace(/\$\{\w+\}/, color));
  }
}

module.exports = {
  content: [{ raw: html, extension: 'html' }],
  safelist: [...dynamicClasses],
  darkMode: 'class',
  theme: {
    extend: {
      colors: {
        brand: { 50: '#eef2ff', 100: '#e0e7ff', 500: '#6366f1', 600: '#4f46e5', 700: '#4338ca' }
      }
    }
  }
};
