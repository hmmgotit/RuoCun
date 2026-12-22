const fs = require('node:fs')
const { outputFiles } = require('esbuild').buildSync({
  entryPoints: ['src/main.tsx'],
  loader: { '.ico': 'dataurl' },
  bundle: true,
  minify: true,
  target: 'chrome112',
  write: false,
  outfile: 'app.js',
  legalComments: 'inline',
  define: { 'process.env.NODE_ENV': '"production"' },
})
const get = (ext) => outputFiles.find((f) => f.path.endsWith(ext)).text
const js = get('.js').replace(/<\/script/gi, '<\\/script')
const hash = require('node:crypto').createHash('sha256').update(js).digest('base64')
const page =
  '<!doctype html><html lang="zh-CN"><head><meta charset="UTF-8"><meta name="viewport" content="width=device-width,initial-scale=1"><meta http-equiv="Content-Security-Policy" content="default-src \'none\'; script-src \'sha256-' +
  hash +
  "'; style-src 'unsafe-inline'; img-src data:; connect-src 'none'; base-uri 'none'; form-action 'none'\"><title>若存</title><style>" +
  get('.css') +
  '</style></head><body><div id="root"></div><script>' +
  js +
  '</script></body></html>'
fs.writeFileSync('index.html', page)
console.log('index.html', Buffer.byteLength(page), 'bytes')
