import { runCLI } from '@wp-playground/cli';

const blueprint = process.argv[2];
if (!['blueprint.json', 'commerce.json'].includes(blueprint)) {
  throw new Error('Unsupported WordPress verification blueprint.');
}

try {
  // The server-sized default starts up to six PHP workers. Two are enough for
  // these disposable smoke/integration checks and fit the verifier's memory cap.
  await runCLI({
    command: 'run-blueprint',
    blueprint,
    workers: 2,
    php: '8.3',
    'site-url': 'http://theme.test',
    'blueprint-may-read-adjacent-files': true,
  });
} catch (error) {
  console.error(error);
  process.exitCode = 1;
}
