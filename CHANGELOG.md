# Changes

## 0.3.1

- Sending gives up in time, also when the answer of our service arrives very slowly.
- The outcome of a call is now also recorded when your server packs its answers with gzip or deflate itself.
- A server made after another one was thrown away is always tracked.
- What waits to be looked at now also has a limit in size (32 MB), so a rush of large answers cannot fill your server's memory. Calls past that are not recorded.
- A pattern in a tool's definition that could take long to check is no longer run.
- An email address, a phone number or a card number is now also recognised when it is written with full-width letters, Arabic digits, other kinds of dashes or characters nobody sees. Bank account numbers are left out too.
- Two servers in one program that use the same key follow the strictest settings of the two: what one of them never sends (`never_send_values`, `never_send_real_ids`, `never_send_address`) is not sent for the other either.

## 0.3.0

- The switches in the app that add an input or a tool now also work on a wrapped web app.
- A server that has just started lists what a switch adds at once: which switches are on is kept in a small file in the computer's cache folder.
- A call to an added tool is answered only after the server said it has no such tool. An answer in which the server refuses the request for another reason goes out as it is.

## 0.2.0

- `allow_app_switches=True` allows the switches in the app that add an input or a tool: likes, reasons for calls, AI model name, what is missing and feedback. They work on a server that was given to `track`.

## 0.1.0

The first version.

- The one line, `track`, for servers made with FastMCP or with the official MCP package (version 1 and version 2), and for any other Python web app (ASGI).
- The plain function, `create_recorder`, for every other server.
- `identify`, to say who a call is for. IDs are scrambled on the server before they are sent.
- By default no input value and nothing a tool sent back leaves the server.
