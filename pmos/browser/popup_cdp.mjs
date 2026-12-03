// Playwright exposes page CDP sessions after the first document commits.
// Relay flattened CDP messages for the popup before that document is sent.
import {createInterface} from 'node:readline';

const input = createInterface({input: process.stdin, crlfDelay: Infinity});
let socket;
const write = value => process.stdout.write(JSON.stringify(value) + '\n');
input.on('line', line => {
  if (socket) {
    socket.send(line);
    return;
  }
  const endpoint = JSON.parse(line);
  if (!/^ws:\/\/127\.0\.0\.1:\d{2,5}\/devtools\/browser\/[A-Za-z0-9-]+$/.test(endpoint)) process.exit(1);
  socket = new WebSocket(endpoint);
  socket.addEventListener('open', () => write({ready: true}));
  socket.addEventListener('message', ({data}) => {
    const message = JSON.parse(data);
    if (message.method === 'Fetch.requestPaused') {
      // Request headers are unnecessary for admission and can include credentials.
      delete message.params.request.headers;
      message.params.responseHeaders = (message.params.responseHeaders ?? []).filter(({name}) =>
        ['content-type', 'content-disposition', 'content-length', 'location'].includes(name.toLowerCase()));
    } else if (!message.id && !['Page.windowOpen', 'Target.attachedToTarget', 'Target.detachedFromTarget',
                                'Target.targetCreated', 'Target.targetDestroyed'].includes(message.method)) {
      return;
    }
    write(message);
  });
  socket.addEventListener('error', () => process.exit(1));
  socket.addEventListener('close', () => process.exit(0));
});
input.on('close', () => process.exit(0));
