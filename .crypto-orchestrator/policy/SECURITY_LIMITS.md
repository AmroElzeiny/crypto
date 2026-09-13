# Security limits

This orchestration layer is an engineering workflow guard, not an operating-system network sandbox.

It reduces accidental unsafe behavior through:
- Claude Code hooks;
- OpenCode agent permissions;
- explicit Offline/Testnet mission modes;
- secret-reading prohibitions;
- mainnet-mutation policy;
- independent evidence review.

It cannot mathematically guarantee that arbitrary repository code executed by a worker is unable to reach the network or load a local secret file.

Therefore:
- keep real mainnet credentials out of development/test environments when possible;
- prefer separate Bybit testnet credentials;
- use least-privilege API keys;
- never give withdrawal permission to development keys;
- run provider-mutating tests only in explicit Testnet missions;
- treat any real-money validation as a manual user-controlled action outside this orchestrator.

A report must never claim that the absence of an observed live mutation proves an OS-level network sandbox existed.
