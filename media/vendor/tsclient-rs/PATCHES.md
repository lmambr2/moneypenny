# Patches on tsclient-rs 0.1.3

Upstream: <https://github.com/dreamhax/tsclient-rs> `0.1.3`.

1. **Voice packet id wrap (debug overflow).** `packet_counter` is `u16`.
   `(p_id + 1) & 0xffff` panics in debug at 65535 because `+` is checked
   before the mask. Music is 50 frames/s → ~22 minutes. Use
   `wrapping_add` (same wrap as release).
2. **`close()` poison.** After that panic, `Mutex::lock().unwrap()` in
   `close()` panics again. Recover with `into_inner()`.
3. **UID-based `ClientEnter` adoption.** Match our cryptographic UID (or
   already-assigned `clid`) instead of `is_auto_nickname_match`, so a second
   client renamed `Nick1` never overwrites our outgoing packet `client_id`.
4. **Direct `udp_send` for control/pings/resends + 1000 ms ping interval.**
   Avoids tokio `socket.send().await` stalling once the voice thread writes
   the same raw UDP fd via `libc::send`.
5. **Unencrypted TS6 ACKs (`0x86`).** Once `crypto_init_complete`, force
   unencrypted ACK bytes (fake MAC + plaintext packet id) matching the
   official TeamSpeak 6 client so the server stops dropping sessions.
