// Serve the Playground request handler on loopback. The PHP runtime has no host mounts.
const http = require('node:http')
const path = require('node:path')
const { readFile } = require('node:fs/promises')
const { createRequire } = require('node:module')

async function storefrontPage(url, site) {
  let target = new URL(url)
  for (let hop = 0; hop < 5 && target.origin === site.origin; hop++) {
    const reply = await fetch(target, { redirect: 'manual' })
    if (reply.status >= 300 && reply.status < 400 && reply.headers.has('location')) {
      target = new URL(reply.headers.get('location'), target)
      continue
    }
    const html = await reply.text()
    if (reply.status === 200 && reply.headers.get('content-type')?.includes('text/html') && html.trim()) return html
    throw new Error(`Preview page ${target.pathname}${target.search} returned HTTP ${reply.status} or an empty page.`)
  }
  throw new Error('Preview link did not resolve within the local storefront: ' + url)
}

async function main() {
  const [tools, coreZip, themeZip, theme, runId, pluginZip, url, workspaceDigest] = process.argv.slice(2)
  const site = new URL(url)
  const cli = createRequire(path.join(tools, 'package.json')).resolve('@wp-playground/cli')
  const sdk = createRequire(cli)
  const { bootWordPressAndRequestHandler } = sdk('@wp-playground/wordpress')
  const { loadNodeRuntime } = sdk('@php-wasm/node')
  const { installPlugin, installTheme } = sdk('@wp-playground/blueprints')
  const archive = async file => new File([await readFile(file)], path.basename(file))
  const handler = await bootWordPressAndRequestHandler({
    siteUrl: url, phpVersion: '8.3', maxPhpInstances: 1, cookieStore: false,
    createPhpRuntime: () => loadNodeRuntime('8.3', { extensions: ['intl'], emscriptenOptions: { processId: 1 } }),
    constants: { WP_HTTP_BLOCK_EXTERNAL: true, DISABLE_WP_CRON: true },
    wordPressZip: await archive(coreZip),
    sqliteIntegrationPluginZip: await archive(path.join(path.dirname(cli), 'sqlite-database-integration.zip')),
  })
  const php = await handler.getPrimaryPhp()
  const assets = path.join(__dirname, 'preview_assets')
  if (!php.isDir('/wordpress/wp-content/mu-plugins')) php.mkdir('/wordpress/wp-content/mu-plugins')
  php.writeFile('/wordpress/wp-content/mu-plugins/i2c-preview.php', await readFile(path.join(assets, 'hooks.php')))
  if (pluginZip) {
    await installPlugin(php, { pluginData: await archive(pluginZip), options: { activate: true } })
  }
  await installTheme(php, {
    themeData: await archive(themeZip), options: { activate: true, targetFolderName: theme },
  })
  const photos = {}
  if (pluginZip) {
    for (const season of ['spring', 'summer', 'autumn', 'winter']) {
      photos[season] = await readFile(path.join(assets, season + '.jpg'))
      php.writeFile('/tmp/preview-' + season + '.jpg', photos[season])
    }
  }
  const setup = await php.run({ code: await readFile(path.join(assets, 'store.php'), 'utf8') })
  if (setup.exitCode !== 0) throw new Error('WordPress preview setup failed: ' + setup.errors)
  if (!php.isFile('/tmp/preview-store.json')) throw new Error('WordPress stopped before the preview catalog was ready. ' + setup.errors)
  const { shop, catalog, candle } = JSON.parse(php.readFileAsText('/tmp/preview-store.json'))
  const imageBase = '/wp-content/themes/' + theme + '/assets/images/'
  const server = http.createServer(async (req, res) => {
    if (req.headers.host !== site.host || !req.url.startsWith('/') || req.url.startsWith('//')) {
      res.writeHead(400).end()
      return
    }
    if (!['GET', 'HEAD'].includes(req.method)) {
      res.writeHead(405, { Allow: 'GET, HEAD' }).end('This storefront preview supports browsing only.')
      return
    }
    try {
      const pathname = new URL(req.url, site).pathname
      if (candle && pluginZip && pathname.startsWith(imageBase) && !php.isFile('/wordpress' + pathname)) {
        const filename = pathname.slice(imageBase.length)
        const match = /^[a-z0-9_-]+\.(?:jpe?g|webp|png)$/i.test(filename) && /spring|summer|autumn|fall|winter|hero/i.exec(filename)
        if (match) {
          const season = match[0].toLowerCase()
          const photo = photos[season === 'hero' || season === 'fall' ? 'autumn' : season]
          res.writeHead(200, { 'content-type': 'image/jpeg', 'cache-control': 'no-store' })
          res.end(req.method === 'HEAD' ? undefined : photo)
          return
        }
      }
      const page = await handler.request({ method: req.method, url: req.url, headers: { host: site.host } })
      const headers = { ...page.headers, 'x-i2c-run': runId, 'x-i2c-workspace-digest': workspaceDigest, 'cache-control': 'no-store' }
      res.writeHead(page.httpStatusCode, headers)
      res.end(req.method === 'HEAD' ? undefined : page.bytes)
    } catch (error) {
      console.error(error.message)
      res.writeHead(500).end('WordPress could not render this page.')
    }
  })
  await new Promise((resolve, reject) => server.once('error', reject).listen(Number(site.port), site.hostname, resolve))
  try {
    const response = await fetch(site, { redirect: 'manual' })
    if (response.status !== 200 || response.headers.get('x-i2c-theme') !== theme ||
        response.headers.get('x-i2c-run') !== runId || response.headers.get('x-i2c-workspace-digest') !== workspaceDigest ||
        !response.headers.get('content-type')?.includes('text/html') ||
        !(await response.text()).trim()) throw new Error('The generated theme did not render its home page.')
    if (shop) {
      const shopUrl = new URL(shop)
      const listing = await storefrontPage(shopUrl, site)
      for (const [season, sample] of Object.entries(catalog)) {
        const url = new URL(shopUrl)
        url.searchParams.set('product_cat', season)
        const collection = await storefrontPage(url, site)
        if (!listing.includes(sample.name) || !collection.includes(sample.name)) {
          throw new Error('Missing sample product on the shop or collection page: ' + url)
        }
        const detail = await storefrontPage(sample.url, site)
        if (!detail.includes(sample.name)) throw new Error('Product detail did not render: ' + sample.url)
      }
      if (Object.keys(catalog).length) console.log('Checked shop, four seasonal collections and four sample product pages.')
    }
    console.log(`Local preview ready: ${site.href}\nKeep this terminal open. Press Ctrl+C to stop.`)
  } catch (error) {
    server.close()
    throw error
  }
}

main().catch(error => { console.error(error.message); process.exit(1) })
