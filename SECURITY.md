# Security

## Report a problem

Please don't open a public issue. Use [Report a vulnerability](https://github.com/brahimxallal/Third-Hand/security/advisories/new) on GitHub, which only I can read. Say which version you use and how to repeat the problem.

I maintain Third Hand alone, so an answer can take a few days. Fixes go into the newest version. Older versions don't get their own.

## How Third Hand protects your rig

- Phones need the pairing code or the PIN from the window on the PC. **Forget paired devices** makes new ones.
- The band view and the camera phone have codes of their own. The band can only read, and the camera phone can only film and get its videos.
- The camera page is encrypted. An iPhone can trust your PC for it with a profile, which counts for private addresses and the name of that PC only. The key for it never leaves the PC.
- The live picture of the camera phone is encrypted as well and goes straight to your PC, without a server on the internet. MediaMTX, the program that takes it, listens for commands from the PC itself only, with words that are new at every start.
- The connection to the phones you play with is not encrypted by Third Hand. Use a network you trust, such as your own hotspot or the Wi-Fi that Third Hand opens on the PC. That Wi-Fi uses WPA2 with a random password of 12 characters, which is made and kept on your PC, shown only in the window there and never written into a log. **Forget paired devices** changes it.
- An installed Third Hand updates itself from this repository only, and checks the file against the fingerprint that GitHub lists.

## Check a download

The files aren't code-signed. Each release lists the SHA-256 fingerprint of its files. Compare it with yours in PowerShell:

```powershell
Get-FileHash ThirdHand-Setup.exe
```
