import { Blob, File } from "node:buffer";

// Vitest 5.1 replaces `Request` to translate jsdom's forms, but it cannot read the files of
// jsdom 31, so a form with a file could not be sent. Use the classes that belong to Node's `fetch`.
// This is JavaScript because the types of Node are not available to the code of the app.
const form = await new Response(new URLSearchParams()).formData();
Object.assign(globalThis, {
  Blob,
  File,
  FormData: form.constructor,
  Request: Object.getPrototypeOf(Request),
});
