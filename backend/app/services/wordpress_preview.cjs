// Serve the Playground request handler on loopback. The PHP runtime has no host mounts.
const http = require('node:http')
const path = require('node:path')
const { readFile } = require('node:fs/promises')
const { createRequire } = require('node:module')

async function main() {
  const [tools, coreZip, themeZip, theme, runId, pluginZip, url] = process.argv.slice(2)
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
  if (pluginZip) {
    await installPlugin(php, { pluginData: await archive(pluginZip), options: { activate: true } })
    await php.run({ code: "<?php require '/wordpress/wp-load.php'; WC_Install::create_pages();" })
  }
  await installTheme(php, {
    themeData: await archive(themeZip), options: { activate: true, targetFolderName: theme },
  })
  if (!php.isDir('/wordpress/wp-content/mu-plugins')) php.mkdir('/wordpress/wp-content/mu-plugins')
  php.writeFile('/wordpress/wp-content/mu-plugins/i2c-preview.php', `<?php
add_filter('pre_wp_mail', '__return_false');
add_filter('template_include', function ($template) {
    if (is_front_page()) header('X-I2C-Theme: ' . get_stylesheet());
    return $template;
}, PHP_INT_MAX);`)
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
      const page = await handler.request({ method: req.method, url: req.url, headers: { host: site.host } })
      const headers = { ...page.headers, 'x-i2c-run': runId, 'cache-control': 'no-store' }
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
        response.headers.get('x-i2c-run') !== runId || !response.headers.get('content-type')?.includes('text/html') ||
        !(await response.text()).trim()) throw new Error('The generated theme did not render its home page.')
    console.log(`Local preview ready: ${site.href}\nKeep this terminal open. Press Ctrl+C to stop.`)
  } catch (error) {
    server.close()
    throw error
  }
}

main().catch(error => { console.error(error.message); process.exit(1) })
