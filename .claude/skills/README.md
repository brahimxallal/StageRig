# Skills for working on Third Hand

Claude Code reads these folders when it works in this repository. They are unchanged copies. To renew one, copy it again from its source, read what changed, and write the new commit here.

| Folder | Source | Commit | Licence |
| --- | --- | --- | --- |
| `executing-plans`, `systematic-debugging`, `test-driven-development`, `requesting-code-review`, `verification-before-completion`, `subagent-driven-development/scripts` | [obra/superpowers](https://github.com/obra/superpowers) | `522986dabe61efd8bee711a6ffe30df679cf6195` | MIT, `licences/superpowers.txt` |
| `karpathy-guidelines` | [multica-ai/andrej-karpathy-skills](https://github.com/multica-ai/andrej-karpathy-skills) | `2c606141936f1eeef17fa3043a72095b4765b9c2` | MIT, as its README says |
| `impeccable` | [pbakaus/impeccable](https://github.com/pbakaus/impeccable) | `a6ee310ec2cd7dd51334d47a111dd25fc38ecdef` | Apache 2.0, `licences/impeccable.txt` and `licences/impeccable-notice.md` |
| `web-design-guidelines` | [vercel-labs/agent-skills](https://github.com/vercel-labs/agent-skills) | `18e8440f8e9eebe072fe1617bf19af957e942a97` | MIT, as its README says |
| `playwright-cli` | [microsoft/playwright-cli](https://github.com/microsoft/playwright-cli) | `e21cc1fbaaff0f57dedc4e1a07f174978f729403` | Apache 2.0, `licences/playwright-cli.txt` |

- `subagent-driven-development` holds only the scripts that `executing-plans` calls.
- `impeccable/scripts/impeccable` downloads its checker from the project's releases the first time it runs, and compares it with `engine-checksums.txt`. With `DO_NOT_TRACK=1` it sends no usage numbers, and with `IMPECCABLE_NO_UPDATE_CHECK=1` it doesn't look for updates.
- `DESIGN.md` in this repository wins where a skill says something else about the pages.
- Nothing in here is part of the installed app.
