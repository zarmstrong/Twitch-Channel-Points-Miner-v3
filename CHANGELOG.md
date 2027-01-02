# Changelog

## [3.32.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.32.1...3.32.2) (2027-01-01)


### Bug Fixes

* **deps:** bump apprise from 2.4.0 to 2.5.0 ([#719](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/719)) ([1f5322c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1f5322c7051fc56f544029b5a846cb189fc66116))
* **drops:** capture a drop's report row once a channel listing says it is claimed ([#707](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/707)) ([8e999e4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8e999e4bba2124c280b286a1d62d7dda59fdc472))
* **drops:** retry a claimed drop's report rows after a failed write ([#718](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/718)) ([79e1daa](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79e1daae39ab678134312dacfdffcbb7953238d6))
* **drops:** skip badge picks outside a reward's categories and rotate stalled ones ([#710](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/710)) ([40ef625](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/40ef62551bc1fdd22621baedf7d89c11067b2782))
* **drops:** take an inventory award as a drop's only inside its window ([#722](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/722)) ([a84d9b7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a84d9b796059f1b4db11fbc56eca52b638aca351))
* **drops:** treat a non-string award or row image as missing in the awarded-drops reconcile ([#725](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/725)) ([a7bdae9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a7bdae990f8ebf26a090d5e0e6a9fe0f06eef8d3)), refs [#721](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/721)


### Documentation

* **agents:** list rows finished on a channel listing's claim among those kept in memory ([#723](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/723)) ([d1192fb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d1192fbd83ed4e99054ce671bcabda493d7e4f6a))

## [3.32.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.32.0...3.32.1) (2026-12-29)


### Bug Fixes

* **points:** group digits in web dashboard balances and chart labels ([#701](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/701)) ([288cbfa](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/288cbfa617b3430c0f0e71f4a35a52de635fa760))
* **points:** reset chart zoom when switching streamers ([#700](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/700)) ([2a14122](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2a141228e2648e81060fda2f9ac6d76394792923))

## [3.32.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.31.0...3.32.0) (2026-12-28)


### Features

* **watch-streak:** retry an unconfirmed watch streak in rounds ([#688](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/688)) ([f44e5e0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f44e5e00ad0b60a7814b41ae21f7b7f2729026b5))


### Bug Fixes

* **config:** warn before a restart discards unsaved edits ([#691](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/691)) ([2bca899](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2bca899d6a17eae23a76f868a8c86cdfbccacc47))
* **drops:** undo a discovered channel's loading when it raises before it is tracked ([#686](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/686)) ([fe0dfc6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/fe0dfc6da7b162904f57d035c622134e21bc3589))
* **email:** report a send as delivered when QUIT or close fails afterwards ([#696](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/696)) ([b584cf9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b584cf9eb405c0e7ac0b4b19f8ba9018925658c5)), refs [#690](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/690)
* **email:** report the send error when QUIT or close also fails afterwards ([#699](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/699)) ([acc80bc](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/acc80bc70e860b733f0ee3f7a306f296ad6c260e)), refs [#697](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/697)
* **email:** report when the SMTP server refuses some recipients ([#689](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/689)) ([ff5e24a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ff5e24ad4c5628d74328e0443f632b0a92407c16))
* **login:** recover a saved login with an empty account ID ([#694](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/694)) ([d8dbd6b](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d8dbd6bfc8d9c1261bd539d1635d3c3f4d78fdf2))
* **points:** keep the newest balance read when two are out at once ([#685](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/685)) ([9a14ac1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9a14ac1a69401d583cdef9b69eb9a76ce90764d8))


### Documentation

* **predictions:** compare strategies using one three-outcome example ([#692](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/692)) ([e1f9a68](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e1f9a68612617c4d0bcac6dbc5a133d2ba5c9752))
* **predictions:** restore the two-outcome side note and document delay mode edge cases ([#698](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/698)) ([5fa02e0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5fa02e0580a2ad7bf4640a47986afe3cad9efe2c)), refs [#695](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/695)
* **windows:** walk through first sign-in and explain how to quit ([#693](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/693)) ([5ab2852](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5ab28529447a0406aad8475ed3f3da8e4a56d343))

## [3.31.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.30.8...3.31.0) (2026-12-26)


### Features

* **pubsub:** add an opt-in Hermes socket for live events ([#674](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/674)) ([fd92f7c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/fd92f7c69cfc41992a4ccaa2ec37bbc6773eb34b))


### Bug Fixes

* **points:** keep the newer balance when a payout or spend is handled late ([#681](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/681)) ([d365c24](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d365c241c4d2dfd13bad9da1f1ae25695b912bc6))
* **points:** take a goal contribution off the balance only once ([#683](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/683)) ([6fd203a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6fd203a6c00b378fa172e1f863fc1bdc061e4b3a))
* **websocket:** keep one subscription when a channel is removed and added again ([#680](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/680)) ([3deec91](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3deec911f93a106ca292f21203ff41f42da91f2d))
* **websocket:** subscribe a topic once when a socket opens during a reconnect's replay ([#676](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/676)) ([5552e6e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5552e6e0834f19e44218e785477bbf4e9fda0ed6))

## [3.30.8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.30.7...3.30.8) (2026-12-24)


### Bug Fixes

* **chat:** stop a stalled IRC connect promptly on macOS and without a traceback ([#657](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/657)) ([8a1e0a5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8a1e0a520f6001689d05495409ceceabce7dd9d5))
* **drops:** finish loading a discovered channel whose topic subscription failed ([#668](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/668)) ([02ecb03](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/02ecb03f8bd4c7bd6fefbcd76158e04738dc2cc3))
* **points:** keep a payout's balance when a slower refresh returns an older one ([#675](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/675)) ([903a273](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/903a273f4f78d3daa67232b8a15d1607e6d4fa1b))

## [3.30.7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.30.6...3.30.7) (2026-12-24)


### Bug Fixes

* **analytics:** set aside a drops_by_category.json with JSON of the wrong shape ([#662](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/662)) ([bee5c42](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bee5c4270cf44c8b240932fc0e5d13cb087eadde))
* **analytics:** show the current balance when points entries share a second ([#663](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/663)) ([f057a15](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f057a15f5d5acec23c6f62fded86a106e61e4d3d))
* **config:** log every failed step when channels are retired ([#667](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/667)) ([ef2a918](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ef2a918b010620c0bf20b9bd4baaf7ea5df05171))
* **drops:** don't call a drop waiting for an account link captured when its channel switches game ([#666](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/666)) ([1e98608](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1e98608fa014c29773981b83d584d2b83618e52c))
* **points:** count gains from the first known balance when a channel's balance load fails ([#659](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/659)) ([f947b57](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f947b577a8a36673986fbb7c32e0f2cadd5b05db))

## [3.30.6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.30.5...3.30.6) (2026-12-24)


### Bug Fixes

* **config:** finish turning Followers off when a kept channel's watch streak fails ([#656](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/656)) ([0a70d72](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0a70d72b140a941d43fe9c324d94a69c0de954a7))
* **drops:** keep the badge catalog thread running when a badge check fails ([#655](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/655)) ([657916d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/657916d26565c85d9bbbf6d4ea313bc8921819d7))
* **streamers:** keep the loading error when the campaign sync start also fails ([#654](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/654)) ([41e2556](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/41e25564a9aa8efcf7b7f2a2b3f9da6576e74cea))

## [3.30.5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.30.4...3.30.5) (2026-12-24)


### Bug Fixes

* **analytics:** keep a channel named like a report file apart from it ([#649](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/649)) ([6caeb75](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6caeb75a2f2f1de99b98209ec655762cbf63cd26))
* **analytics:** set aside a streamer analytics file with JSON of the wrong shape ([#646](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/646)) ([a8e23c8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a8e23c88af3ba2c26b8e0cb611265d5881c20c89))
* **categories:** retire a channel whole when a step of it fails ([#652](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/652)) ([853cd91](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/853cd91ab31117fd2ca7e930f3fc702d74716352))
* **config:** keep the config watcher running when config.py calls exit() ([#644](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/644)) ([b0558f3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b0558f317c34fdb64ebcff39e7c6d54261d80649)), refs [#617](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/617)
* **drops:** say when a category channel is left with no campaigns ([#650](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/650)) ([17b9dbc](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/17b9dbc56582f75f83de35d90e91287918da6615))

## [3.30.4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.30.3...3.30.4) (2026-12-23)


### Bug Fixes

* **drops:** say when a category channel switched games instead of calling its drops captured ([#639](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/639)) ([50b6bc5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/50b6bc50f050784e5bc2a5f022181fb8ca0ceafe))

## [3.30.3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.30.2...3.30.3) (2026-12-22)


### Bug Fixes

* **config:** reconcile partially added streamers when a failed reload is reverted ([#631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/631)) ([43db952](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/43db95238d6778a4ed2ad436f2c7d557509deb55))

## [3.30.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.30.1...3.30.2) (2026-12-22)


### Bug Fixes

* **analytics:** a failed migration no longer leaves a read-only backup that blocks later starts on Windows ([#625](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/625)) ([837fbf6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/837fbf6a3c052bfc8719ce41931f67c31da4ee7f))
* **analytics:** keep a payout's accounting when its analytics file can't be read ([#622](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/622)) ([6825cac](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6825cac9dab0457f4f4634ecce99e71a7116da0e)), refs [#613](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/613)
* **config:** finish every STREAMERS removal when a retirement step raises ([#627](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/627)) ([89e88ff](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/89e88ffbc2c5def67693e3c8cd8902e12488a6b1))
* **config:** restore follower settings after a partially failed reload ([#624](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/624)) ([c82b051](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/c82b051d624953042f7ee15f5c19f2d178b4d34d))
* **config:** restore the badge switch when a failed reload is reverted ([#633](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/633)) ([0d23284](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0d23284663d43c74a5250a1eccbb613738376654))
* **pubsub:** skip channels retired during a bonus-claim fallback pass ([#619](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/619)) ([7f87ae8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7f87ae837198a805b15a90cf10fc53ac171bab19))


### Documentation

* **config:** say a failed config reload is retried on the next poll ([#618](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/618)) ([25e1c2b](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/25e1c2b50463784a81245a6fe49421eceba38fa0)), refs [#611](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/611)

## [3.30.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.30.0...3.30.1) (2026-12-21)


### Bug Fixes

* **analytics:** fsync journal records and the migration backup, read dashboard files under the writers' locks ([#615](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/615)) ([b90388c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b90388cdf01af196f045609701058d0fa29d8811))

## [3.30.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.29.2...3.30.0) (2026-12-21)


### Features

* **config:** apply a reloaded blacklist without a restart ([#585](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/585)) ([fe013c6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/fe013c64b24be82b12be288c20da4d08d810d06d))
* **drops:** mine quests tied to one game (isSitewide: false) ([#570](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/570)) ([19d85af](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/19d85afde75891086136a24c3eab8c4f4b27ca87))
* **notifications:** add a DROPS_EXHAUSTED event for when nothing is left to earn ([#592](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/592)) ([57bd700](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/57bd700be82279300b2a2ff81db9a02a12f90a60))
* **notifications:** add discord embeds and webhook protection ([#578](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/578)) ([261b750](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/261b750a3e3b9dfc71651a5e1cad7352d3b27d8d))
* **notifications:** say where a claimed code reward is ([#583](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/583)) ([121237e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/121237ee7ad9cc23f240931ce2da00e423added7)), refs [#566](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/566)
* **pubsub:** claim watched channels' bonuses when PubSub can't deliver them ([#594](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/594)) ([9675ec8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9675ec8f413a7b0d5efdd796765cf6fa3b172cc4))
* **watch-streak:** report streaks that could not be earned ([#561](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/561)) ([1a117cb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1a117cbeb481ba163c715be64c8e9ff732ec6dbf))
* **watch:** add a daily watch pause schedule ([#588](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/588)) ([0c93736](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0c93736d03e143ae95c31f952f7afc190a20966a))
* **watch:** default watch events to gql ([#581](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/581)) ([6e62df9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6e62df95fe41923748a64c9416c290f7705fa0b6))
* **watch:** detect uncredited watch time and add a GQL sendSpadeEvents transport ([#568](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/568)) ([07d56b8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/07d56b82a80c95b29898161cbdafb9f2f364b1d0))


### Bug Fixes

* **analytics:** write analytics files durably and set aside unreadable ones at startup ([#610](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/610)) ([6aac980](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6aac980bd3560689251b74b45dfcbd989c977537))
* **config:** repair live values when a failed reload's file is restored ([#601](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/601)) ([cd536a9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cd536a9cccba345bd5737403694ff54ff2f78be5))
* **config:** retry a category refresh that failed during a config reload ([#595](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/595)) ([b152acb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b152acbf8b9252f853215ceb4fe9748833c782a3))
* **config:** retry the badge check a category reload asked for ([#602](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/602)) ([92eade8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/92eade881ed304797b9e179a3fe2230bd20a856e))
* **config:** retry the category recheck a retired channel asked for ([#597](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/597)) ([cc24fa4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cc24fa45afd653d598769d1323dd46cb7ef555a6))
* **drops:** judge a quest drop's badge under every category it counts in ([#559](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/559)) ([5c7f33d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5c7f33dd508fc98b2551df909c0176814c7ecc9d))
* **drops:** stop the quest reward-claim thread on stop_drop_claim_workers ([#577](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/577)) ([8da52e7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8da52e7bdfa6a05dfca69aa3caf82b23f1530111))
* **pubsub:** handle distinct payouts that share a timestamp ([#572](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/572)) ([0e1fe29](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0e1fe29f2da9c222a5fcba29494c02efe50440c9))
* **restart:** wait for a game Drop claim the campaign sync is sending inline ([#591](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/591)) ([60e8645](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/60e864597394854775cfc7eafec455ab452e3794))
* **restart:** wait for a quest claim the campaign sync is still sending ([#586](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/586)) ([99f8bb2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/99f8bb2de4d9477c8359fab66fe03316f30f3f59)), refs [#584](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/584)
* **restart:** wait for the quest reward-claim thread before History stops ([#582](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/582)) ([3c297a8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3c297a8717d6f41474be5ce47c9f580a64f36972)), refs [#576](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/576)


### Documentation

* **agents:** list the Stream watch locks and the _WATCH_CREDIT_LOCK leaf rule ([#571](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/571)) ([4d4f39e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4d4f39ec2c3bf12d14b1171ef6b545bcf6760459))
* **quests:** say which inventory query lists reward campaigns in progress ([#573](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/573)) ([539acc0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/539acc00c0053add160771b97715866b67d99c30))
* **watch:** record TV and Android transport verification ([#579](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/579)) ([3e1ff24](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3e1ff24124cd8266fb957b8eaf984f436283cf09))

## [3.29.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.29.1...3.29.2) (2026-12-14)


### Bug Fixes

* **quests:** skip badge-filtered drops in the lane-wait check ([#556](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/556)) ([4fa5015](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4fa50158d162bfd3fe677ba937aeb7bb2c0d046f)), closes [#549](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/549) [#358](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/358)

## [3.29.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.29.0...3.29.1) (2026-12-11)


### Bug Fixes

* **deps:** bump apprise from 2.3.0 to 2.4.0 ([#547](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/547)) ([bfcf1ac](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bfcf1acae1127688ff616ff304f6741348af8999))
* **quests:** skip owned-badge drops in the quests-only wildcard pass ([#550](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/550)) ([ad92042](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ad9204295cc55f31551e392cbc369ce415e5ec32)), closes [#544](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/544)


### Documentation

* **agents:** list the selected-lanes store's lock as a leaf lock ([#553](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/553)) ([42136a5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/42136a526697b858cff13d5918617b4357a3bec8))
* **agents:** say quest repeat numbers start over after a restart only when nothing saved fits ([#545](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/545)) ([9997528](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9997528f572429686cbc850a4a5a9ce353baaa19))

## [3.29.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.28.0...3.29.0) (2026-12-10)


### Features

* **quests:** mine only the lane selected on each reward track ([#535](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/535)) ([d189201](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d189201225ce7f5393b4db4b5d38a6542e86affe))
* **quests:** name pool rewards after their contents ([#541](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/541)) ([7ede5e4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7ede5e4a3e6c3e8493df58678d21ae18b711db6c))


### Bug Fixes

* **quests:** keep a game in quests-only mode only for a quest with something left to watch ([#537](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/537)) ([2b81673](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2b816735aa1c251b1039589a7fcaffdc651027d9))

## [3.28.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.27.0...3.28.0) (2026-12-09)


### Features

* **quests:** optionally mine watch-earned quests outside configured categories ([#533](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/533)) ([aeeace8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/aeeace8cc8eedbe4f2b27b713398fa9f16cbbdf0))


### Bug Fixes

* **quests:** keep a repeat's ID across a restart whichever way Twitch counts it ([#527](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/527)) ([70610e8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/70610e8dd2f6dfa247a6ce646cf108870bf58f45))
* **quests:** mine single-lane tracks and log lane waits and unreachable repeats ([#526](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/526)) ([f799773](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f7997735245f83b292628f51b4f39a4cc47802c3))
* **quests:** run the claim pass a listing asked for when the pass it waited on fails ([#517](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/517)) ([1ba618f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1ba618fc07004cbe4e99df3cea3735deb3683a93)), closes [#512](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/512)
* **quests:** send the next waiting claim without waiting for an accepted claim's report rows ([#518](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/518)) ([ce0215a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ce0215a0d64ab5d9f8e7a77f885181ffce3edde2))


### Performance Improvements

* **drops:** index saved drop marks by drop ID ([#519](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/519)) ([e62cd5d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e62cd5d0d1252a18f13e60cc689c038862d28338))


### Documentation

* **agents:** describe the claim report writer and the opt-in mypy check ([#522](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/522)) ([a756786](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a75678619476d09794957e5711d3ce16c77cd740))
* **agents:** list the claim report writer and its leaf lock, and say where the dashboard's settings live ([#523](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/523)) ([ac91034](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ac91034e2c97b8b74a9dcb3605860d24df59b070))
* **drops:** say repeat numbering is saved across restarts when it fits ([#529](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/529)) ([0203b7a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0203b7a59825f4a621853aaf6fa38df33ca4a332)), closes [#528](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/528)

## [3.27.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.26.0...3.27.0) (2026-12-08)


### Features

* **history:** record game event drops awarded without a claim ([#503](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/503)) ([ab8891a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ab8891a0afc81f60002aef7e18f63aa55c998c71))


### Bug Fixes

* **config:** make the reload after an unanswered save wait for that exact write ([#505](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/505)) ([5642b6e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5642b6e60ff22c23acf2552d12fe52e6809c557a))
* **drops:** keep a restored captured drop over a stale inventory write ([#501](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/501)) ([588e23d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/588e23d87a0833dec413a0277db54e38f2f3615d)), closes [#483](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/483)
* **drops:** keep gist-only finished campaigns finished after a restart without analytics ([#504](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/504)) ([00f0863](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/00f0863715831f304ac7acb38918106041b6a199))
* **drops:** keep still-live incumbents under random category sort ([#516](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/516)) ([195d556](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/195d556087f3f6248e3f85387f9142426ddd0253))
* **drops:** keep the Drops pick when the Drops-enabled directory omits it in a mixed game ([#499](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/499)) ([12fb9fb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/12fb9fbe9cde1a04ff44eb8f4647d29846259072))
* **drops:** re-key restored report rows so a drop under an old key keeps one row ([#508](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/508)) ([142aafc](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/142aafc3976161792525f6af346cc21decb4b4cd))
* **drops:** roll back only the variant whose quest-row write failed ([#497](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/497)) ([4287a03](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4287a03201a59d5ce056b1bd780e61a87b09e885)), closes [#490](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/490)
* **history:** list every stored streamer spelling under its cleaned name ([#509](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/509)) ([61320c4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/61320c4857ee75925fb3aa092460086a49fc5048))
* **history:** match every stored streamer spelling in the panels' streamer filter ([#498](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/498)) ([cae1134](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cae1134e1dc76b25a4ef90f14b9e29691936c410)), closes [#492](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/492)
* **history:** re-read the database version after a write takes its lock ([#506](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/506)) ([72691e7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/72691e704e0f053dd729b0e2aa4af83398af36f0))
* **quests:** accept limited and statusless reward-group claims, skip account-link check, log unknown group statuses ([#502](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/502)) ([a868832](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a868832b5ec15cc6a93f3901f8e0815731d19a13))
* **quests:** order a retried channel listing by the send that answered ([#507](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/507)) ([cd65b66](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cd65b664a90a3d01b948441aebb643cd11cabcd1)), closes [#362](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/362)
* **quests:** wake the claim thread for a sooner retry and keep the retries a failed pass took ([#510](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/510)) ([0b62308](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0b6230845ffd7e0d5cf52ecd370372cdb4259122))
* **streamers:** start the campaign sync worker when explicit streamers is turned on at runtime ([#496](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/496)) ([d6470a1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d6470a1bdb73a75bd29972a8727e6186d8765ea4)), closes [#489](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/489)


### Documentation

* **agents:** say a restored captured drop row is kept like one captured this session ([#514](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/514)) ([d838c3f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d838c3fd2f78184ab3fe8ca0281e80d53fed6bb8))

## [3.26.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.25.2...3.26.0) (2026-12-07)


### Features

* **dashboard:** configure every streamer setting from a Configure dialog ([#480](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/480)) ([883ba04](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/883ba04bdeb7abeea3bfc0f937fddce96b8f04f1))


### Bug Fixes

* **config:** turn each stream source on and off with its own setting, in config.py and the Config tab ([#482](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/482)) ([a4dda48](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a4dda48f6dd2cde4833a638fc467e0eb88a0cba9))
* **dashboard:** keep unsaved Config tab edits when another section is saved ([#468](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/468)) ([2b155b6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2b155b6e47eef13cef39065e4c2b0e2c9fbdef0b))
* **drops:** free the Drops slot once a channel lists every drop of its campaign claimed ([#493](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/493)) ([30a4178](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/30a4178e572f04b7498ede9172d1c193260a4d85))
* **drops:** keep finished drops finished across a restart without the daily report ([#476](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/476)) ([11ee747](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/11ee747a0cb7a9ccbf3b10551c5667a750287cbe))
* **drops:** keep one ordered record of what the listings said about a quest Twitch closed ([#469](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/469)) ([5b05330](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5b05330fe36f94f41f0402f5838d189a0bc4b9c2))
* **drops:** stop watching for a drop Twitch reports finished but holds for a game account link ([#474](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/474)) ([2fae752](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2fae75287f21364ab85051797fb3d66bbe036555))
* **drops:** write the Drops report files outside the in-memory report's lock ([#467](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/467)) ([9ec571b](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9ec571b5698108418d54105f56deee41b70d78e5))
* **history:** let streamers outside the 365-day range or with only events be deleted from the History tab ([#481](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/481)) ([837d776](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/837d776655a7a6cc050b015bd624781b3ba31f03))


### Documentation

* **agents:** call the captured-row case the other lock-order exception ([#485](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/485)) ([4ca0e4c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4ca0e4cda17ec1181b88722939cc0bc8ca7919d9))

## [3.25.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.25.1...3.25.2) (2026-12-03)


### Bug Fixes

* **drops:** keep captured drops finished across a restart ([#471](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/471)) ([49fdfa3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/49fdfa363093b668a0ce7e661e5d09791e4c26c8))

## [3.25.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.25.0...3.25.1) (2026-12-02)


### Bug Fixes

* **analytics:** count only a gone server as a restart when the header is missing ([#446](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/446)) ([9829dbd](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9829dbd79be17710e097909b2bed598bdd18658f)), closes [#391](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/391)
* **analytics:** say a restart could not be confirmed instead of that the miner has not come back ([9829dbd](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9829dbd79be17710e097909b2bed598bdd18658f))
* **config:** keep the versioned backup when the late-import repair can't update it ([#464](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/464)) ([977451d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/977451d4515d8aa3d4ccfe8d681faf3ab07eeef5)), closes [#463](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/463)
* **config:** make the Config tab's stream source switches show what the miner runs ([#441](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/441)) ([2ea03f2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2ea03f2386a3f01aa11355c143d21ceec60e6e22))
* **config:** repair a config an earlier migration left with an import below its use ([#440](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/440)) ([7322524](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/732252491a6e892260760d0eb9125186b639edc6)), closes [#363](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/363)
* **drops:** count streams and categories in the drop pick log line ([#448](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/448)) ([0121c18](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0121c1857bfae65dfbe5c49c528bdb73fceb759a)), closes [#355](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/355)
* **drops:** give a quest the miner can't watch for its own skip reason ([#449](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/449)) ([a8be5c8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a8be5c89d8d396cde1ae872968aaee5295fc306c)), closes [#354](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/354)
* **drops:** store the reward groups that loaded and flag a quest whose other groups failed ([#460](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/460)) ([f18da4d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f18da4d5ce217ae1d94b196933ba78533acee3de)), closes [#459](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/459)
* **history:** end a stream when it was last seen live, not when the miner noticed ([#458](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/458)) ([9c3e93e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9c3e93e912c76d17ae0071bcdd704994b11ae69c)), closes [#455](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/455)
* **history:** hide internal streak confirmations from Recent events ([90d57fa](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/90d57fa3999c55ce34743909d52020ac4e04c38a))
* **history:** keep one watch_streak_confirmed row per broadcast ([#457](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/457)) ([81efba6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/81efba6e5ae5dd0f2683bc55d9cb20d1ddb04786)), closes [#453](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/453)
* **history:** keep the live streak badge current ([#452](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/452)) ([90d57fa](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/90d57fa3999c55ce34743909d52020ac4e04c38a))
* **history:** leave streak confirmations out of the streamer detail events ([#456](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/456)) ([6ac05bc](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6ac05bc6a417fc4c734eb706700de088af482c4b)), closes [#454](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/454)
* **history:** restore cached streak badges after a restart ([90d57fa](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/90d57fa3999c55ce34743909d52020ac4e04c38a))
* **login:** keep a TV login whose account lookup can't reach Twitch ([371f412](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/371f412086a0ba4fdd1084490ae9c00b8556cc25))
* **login:** retry a saved login's account lookup on network errors ([#438](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/438)) ([371f412](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/371f412086a0ba4fdd1084490ae9c00b8556cc25)), closes [#434](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/434)
* **login:** save the account id that a saved login was missing ([371f412](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/371f412086a0ba4fdd1084490ae9c00b8556cc25))
* **migration:** remove every miner password entry, not just the first ([977451d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/977451d4515d8aa3d4ccfe8d681faf3ab07eeef5))
* **nightly:** never publish a commit the latest release already contains ([4ba513d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4ba513d13eca9375ec0514c5c742aa4894bb0d88))
* **nightly:** publish a leftover draft nightly release instead of failing ([#439](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/439)) ([4ba513d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4ba513d13eca9375ec0514c5c742aa4894bb0d88))
* **release:** count only plain MAJOR.MINOR.PATCH tags as full releases ([4ba513d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4ba513d13eca9375ec0514c5c742aa4894bb0d88))


### Documentation

* **drops:** say a report row is written under the report-order lock, not the watch-reward lock ([#445](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/445)) ([4de8f80](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4de8f80c9a1591d4cfd0df8bc50ed4cc1394e176)), closes [#389](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/389)
* link the project's Discord server ([#465](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/465)) ([63fbe96](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/63fbe96cb8fd1b39514b3983ae1f797dfd01c52e))

## [3.25.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.24.0...3.25.0) (2026-11-29)


### Features

* **history:** configure History and import analytics data from the Config tab ([#409](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/409)) ([f65bf8e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f65bf8e9f9b6abab06b7bcb7ef810c483eb3e325))
* **history:** record claimed drops and per-game totals ([#412](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/412)) ([a2ec017](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a2ec0175ccfd89548482853687551146338efc99)), closes [#413](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/413)


### Bug Fixes

* **config:** edit config.py files that start with a UTF-8 BOM or use CR-only line breaks ([2d9bc9a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2d9bc9ac6ecd0b1cc8fdccfee5d261ca39f7ee09))
* **config:** insert imports and CONFIG_VERSION where the config can use them ([#327](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/327)) ([#339](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/339)) ([d68e069](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d68e06974fafff183650fc998da3b7d58850959e))
* **config:** keep config.py parseable when a comment contains U+2028 or a form feed ([#417](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/417)) ([2d9bc9a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2d9bc9ac6ecd0b1cc8fdccfee5d261ca39f7ee09)), closes [#410](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/410) [#411](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/411)
* **config:** never restore a stale backup over a valid config.py when migration output is invalid ([d68e069](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d68e06974fafff183650fc998da3b7d58850959e))
* **config:** refuse Config tab saves that ** unpacking would override ([#411](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/411)) ([2d9bc9a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2d9bc9ac6ecd0b1cc8fdccfee5d261ca39f7ee09))
* **config:** replace notifier and LoggerSettings arguments passed positionally instead of repeating them as keywords ([2d9bc9a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2d9bc9ac6ecd0b1cc8fdccfee5d261ca39f7ee09))
* **drops:** save each reward of an accepted claim to the Drops data on its own ([#432](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/432)) ([6a37634](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6a376344dc586ba4075bd71be112bc1fb9907b09))
* **drops:** serialize replacing drops_by_category.json so Windows readers don't fail ([a2ec017](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a2ec0175ccfd89548482853687551146338efc99))
* **drops:** stop drop claim workers on a requested restart ([#430](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/430)) ([f01bcc8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f01bcc8904ee94a388c09691deb2a2a7daf4776e))
* **drops:** stop drop claim workers when the miner stops ([#424](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/424)) ([8bcacf3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8bcacf365458b90a0e0bf6f0c1bb8f9a77602ac6)), closes [#418](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/418)
* **history:** check the database version before every History write and never create a missing database from one ([4f50602](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4f5060279a7caa7e424273e414d77f5dd19a1f57))
* **history:** don't rebuild a database written by a newer build ([#426](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/426)) ([48974f9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/48974f97551fb34dd45f8eb8cd21bfeb4adaf79e)), closes [#415](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/415)
* **login:** don't crash when Twitch has no account for the username ([#423](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/423)) ([284a0b2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/284a0b277129cbb969d5a8dfe3ea6ca5e251c107)), closes [#401](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/401)
* **login:** stop the miner when a TV login or a saved login's account lookup fails instead of starting with no account id ([284a0b2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/284a0b277129cbb969d5a8dfe3ea6ca5e251c107))
* **predictions:** report a bet placed by hand from what Twitch says was bet ([#407](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/407)) ([79c8f7f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79c8f7fda3a953147851212013968b33f2a9d735)), closes [#404](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/404)
* **pubsub:** keep drop events for different drops that share a timestamp ([#421](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/421)) ([81fa374](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/81fa374b15be63f64252b28003b9370eb0647d70)), closes [#416](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/416)
* **pubsub:** tell drop events apart by drop instance when there is no drop id ([#428](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/428)) ([c73dd7e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/c73dd7eececf5645c69ae2ce00b08931bf52b035))


### Performance Improvements

* **history:** read the database version once a minute while idle ([#433](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/433)) ([4f50602](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4f5060279a7caa7e424273e414d77f5dd19a1f57))


### Documentation

* **history:** describe the Python 3.11 caveat for a database a newer build upgraded ([4f50602](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4f5060279a7caa7e424273e414d77f5dd19a1f57))

## [3.24.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.23.0...3.24.0) (2026-11-28)


### Features

* **analytics:** add History dashboard tab ([#366](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/366)) ([582b86c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/582b86cced8f2bbfe5f510a33c79890d6b720df3))
* **analytics:** record History from a journal the miner writes ([#394](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/394)) ([cac8576](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cac857678292ee869b49b830ece0176cde20f268))
* **history:** add a Delete history action to the streamer drill-down ([#396](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/396)) ([5b291cf](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5b291cf0dd80d60bf033b94c6161b8da448aa92a))
* **history:** import existing analytics data into History once ([#408](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/408)) ([4def138](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4def138424fcb3c752cf98a4f388ee51ae143320))


### Bug Fixes

* **analytics:** History tab follow-ups for [#366](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/366) ([#395](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/395)) ([dfc4a91](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dfc4a91becfcac1de93018a49ad1f566df36404c))
* **deps:** bump apprise from 2.2.0 to 2.3.0 ([#400](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/400)) ([df12f0e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/df12f0e233c3154fdd6441656032fe81590539b9))


### Documentation

* **analytics:** document History's journal, storage, limits and API ([cac8576](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cac857678292ee869b49b830ece0176cde20f268))

## [3.23.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.22.0...3.23.0) (2026-11-24)


### Features

* **analytics:** add trusted proxy authentication and dashboard restart ([#350](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/350)) ([8299592](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8299592c3e2b8fcaa7c5551ef483d197b8fb6c7c))
* **runner:** stop with instructions instead of running a legacy run.py unchanged ([#388](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/388)) ([45553bd](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/45553bda58d2dd6700cbd8964b930fbe541e49e2))
* **watch-streak:** add watch_streak_max_minutes to set when an unconfirmed pending streak stops being prioritized (default 20, 11-60) ([#374](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/374)) ([8a9e7b3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8a9e7b379e7e3cf71a61fb37e2a8f4b61dc8a2a2))
* **watch-streak:** farm pending streaks until Twitch confirms ([#349](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/349)) ([f66b5c2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f66b5c21961a294ac594d43ef83a6b84624c0480))


### Bug Fixes

* **analytics:** don't report a restart the miner never answered ([#387](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/387)) ([7b3d1f7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7b3d1f78a54fd5c66c276726cddd347b00ebbb74))
* **analytics:** read URLs and bare IPv6 addresses in allowed_hosts ([#384](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/384)) ([2b684a0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2b684a090231d1d8ce4427b300197d78223cc967))
* **analytics:** reload the dashboard when the restarted miner is back ([#386](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/386)) ([502e34e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/502e34eb020b474670011d79560d61a72bc0aac6))
* **analytics:** restart from the dashboard while the TV login waits for its code ([#385](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/385)) ([8095eff](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8095eff7516a17e8ae2e166f24e3640cc1ecba6e))
* **chat:** interrupt a stalled IRC connect when a chat is stopped ([#326](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/326)) ([#341](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/341)) ([02b47fb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/02b47fb5dc7cb56cdfae9ef3d5a22a19665b4c68))
* **chat:** say a chat is joined only once Twitch accepts it, and warn when the login is refused ([#346](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/346)) ([#347](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/347)) ([050d242](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/050d242484316840a691f5bfbde699cb3e25bc37))
* **drops:** do not hold the quest record lock while a report row is written ([#373](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/373)) ([#378](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/378)) ([ef3a9de](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ef3a9deb3865d04944fa27664675729065a4b104))
* **drops:** quest claim, repeat-window and report fixes from review of [#348](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/348) ([#372](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/372)) ([1cde640](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1cde64036ed42b8b17d2bcee1cbecefaa34fce20))
* **drops:** send a refused reward claim again from the claim thread, not the main loop ([#370](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/370)) ([#375](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/375)) ([5cd152a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5cd152a7af9907f3315b89f625e8d19e862f5f1e))
* **drops:** watch a reward repeat from the sync pass after its window opens ([#371](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/371)) ([#376](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/376)) ([8fc33fd](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8fc33fdf60663b635c3397356890a430563bed1d))
* **migration:** keep the converted config when run.py is a bind-mounted file that can't be renamed ([#388](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/388)) ([45553bd](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/45553bda58d2dd6700cbd8964b930fbe541e49e2))
* **migration:** move miner.mine(streamers=[...]) into STREAMERS when converting run.py ([#388](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/388)) ([45553bd](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/45553bda58d2dd6700cbd8964b930fbe541e49e2))
* **release:** keep Docker notes and publish releases left by a failed run ([#275](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/275)) ([#343](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/343)) ([8165cd0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8165cd0085e82c6e20b9e656496ac6408e765e77))
* **watch-streak:** cap unconfirmed pending streaks and fix streak timing ([#374](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/374)) ([8a9e7b3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8a9e7b379e7e3cf71a61fb37e2a8f4b61dc8a2a2))


### Documentation

* **analytics:** add a Traefik and Authelia setup guide ([8299592](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8299592c3e2b8fcaa7c5551ef483d197b8fb6c7c))
* explain the nightly builds ([#359](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/359)) ([#365](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/365)) ([ec0b715](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ec0b7150419fa59acf903b2fe3fe5760a9e27e2a))
* point project contact and links at the current maintainer ([#367](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/367)) ([12ac984](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/12ac9847772b19b519ace11d9d3398c42306c17f))

## [3.22.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.21.1...3.22.0) (2026-11-19)


### Features

* **drops:** mine watch-time reward campaigns (quests) ([#348](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/348)) ([#357](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/357)) ([ccd1753](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ccd17538476be66914be89d8dcdf38ef909f619e))


### Bug Fixes

* **docker:** move latest only for the newest stable release ([#265](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/265)) ([#342](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/342)) ([f972ab7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f972ab7f80fdf96510ce13b660ec6e52acb938be))
* **drops:** skip channels the account is banned or timed out in ([#331](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/331)) ([#340](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/340)) ([fab99e7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/fab99e7d5955467166f1d8987df062cef2fb4de0))


### Performance Improvements

* **drops:** read per-minute drop progress from DropCurrentSessionContext instead of the full Inventory ([#330](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/330)) ([#336](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/336)) ([d182dd3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d182dd3fec8d9aee43c07b1887479d7b479af5b8))
* **drops:** stop requesting the nonexistent Helix drops/campaigns endpoint ([#329](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/329)) ([#337](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/337)) ([47aaeb4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/47aaeb4530501f80163a36232c71f4de9eb6ec72))
* **http:** reuse HTTPS connections for GQL, spade and Helix requests ([#344](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/344)) ([#345](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/345)) ([8bba7d7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8bba7d7c4e2b66934fdfebf1bc86a9ef3be7b9cb))


### Documentation

* add a security policy ([#334](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/334)) ([f6892f2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f6892f29556f2d738013cba4fd1438797e34acf0))

## [3.21.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.21.0...3.21.1) (2026-11-15)


### Bug Fixes

* **analytics:** add Subresource Integrity hashes to the dashboard's CDN scripts and stylesheets ([a09078c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a09078cbe89f0a601b08753ad3f80aaab1f05567))
* **analytics:** blame another program only when the dashboard port is actually in use ([a09078c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a09078cbe89f0a601b08753ad3f80aaab1f05567))
* **analytics:** escape series names and reasons in the chart tooltip ([a09078c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a09078cbe89f0a601b08753ad3f80aaab1f05567))
* **analytics:** harden the dashboard against DNS rebinding, cross-site requests and path traversal ([#303](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/303)) ([a09078c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a09078cbe89f0a601b08753ad3f80aaab1f05567))
* **analytics:** show the logger's actual log file in the dashboard Logs tab ([#316](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/316)) ([2d6a21b](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2d6a21b9eaca7c6b89640fa529b6b671b6aca769))
* **bet:** stop stealth mode from computing a negative bet ([#298](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/298)) ([159286a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/159286a4cfa2d6f7c334700acde06495077b9da2))
* **chat:** keep a removed streamer's chat from rejoining, including after the miner stops ([a52647f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a52647f0d10d8380edd964221605ed69176a4911))
* **chat:** let a stopped chat leave promptly while the TLS probe or IRC client setup is still running ([a52647f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a52647f0d10d8380edd964221605ed69176a4911))
* **chat:** never send the IRC token over plaintext unless TCPM_ALLOW_PLAINTEXT_IRC is set ([#302](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/302)) ([a52647f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a52647f0d10d8380edd964221605ed69176a4911)), closes [#264](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/264)
* **chat:** rejoin a chat whose thread ended instead of raising "threads can only be started once" ([a52647f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a52647f0d10d8380edd964221605ed69176a4911))
* **chat:** retry IRC TLS with backoff and join once a handshake succeeds instead of skipping the chat ([a52647f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a52647f0d10d8380edd964221605ed69176a4911))
* **chat:** run IRC chat threads as daemons, so a chat that is still connecting can't keep the process alive ([d25ee30](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d25ee30ce7fffcab3a963cbfd876bb22aa24615e))
* **config:** edit STREAMERS in place so dashboard changes keep comments and settings ([#315](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/315)) ([c470a5c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/c470a5c54055e380823dcd021643fbbac0115500))
* **config:** keep the platform-dependent emoji default when migrating config.py ([#306](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/306)) ([dadeda0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dadeda0262c458d3739da3a300ab3a0250d4886a))
* **config:** require every constructor argument when enabling a notifier from the dashboard ([#304](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/304)) ([7809377](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7809377851f5b2a0e2e84b91250c8e0e20c2f624))
* **config:** use byte columns and real line breaks when migrating config.py ([#317](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/317)) ([df59189](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/df59189cef4bcd018ef9cf59b90f5a483b913698))
* **drops:** apply each inventory read's completed campaigns and badge signatures under one lock ([341047d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/341047d478ef01b2df7c2f733199685521b70d68))
* **drops:** forget a reopened campaign's badge signature so badge and gist discovery mine it again ([341047d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/341047d478ef01b2df7c2f733199685521b70d68))
* **drops:** mine a completed campaign again when Twitch adds a drop to it ([#311](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/311)) ([341047d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/341047d478ef01b2df7c2f733199685521b70d68))
* **drops:** reopen a completed campaign only when the inventory loaded its completed reward list ([341047d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/341047d478ef01b2df7c2f733199685521b70d68))
* **drops:** replace the completed campaign set under a lock so category discovery cannot fail mid-iteration ([341047d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/341047d478ef01b2df7c2f733199685521b70d68))
* **drops:** stop repeating the dashboard error when Twitch withholds campaigns from the Android login ([#310](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/310)) ([336f85b](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/336f85b95d837b9e8fd992c5b61411ae0769f460))
* **drops:** update the Android dashboard withheld streak under a lock so the warning is logged exactly once ([336f85b](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/336f85b95d837b9e8fd992c5b61411ae0769f460))
* **lifecycle:** stop workers when the miner stops, close stale websockets and reconnect off the main loop ([#318](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/318)) ([d25ee30](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d25ee30ce7fffcab3a963cbfd876bb22aa24615e))
* **matrix:** accept a login token only from a successful response ([e1ce128](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e1ce128f3d2fdd9e70057082a32addf4af4e532d))
* **matrix:** back off after a failed login, honouring the homeserver's Retry-After or retry_after_ms ([e1ce128](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e1ce128f3d2fdd9e70057082a32addf4af4e532d))
* **matrix:** keep the password and access token out of the Matrix repr ([e1ce128](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e1ce128f3d2fdd9e70057082a32addf4af4e532d))
* **matrix:** log in again and resend the message once when the access token is rejected ([e1ce128](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e1ce128f3d2fdd9e70057082a32addf4af4e532d))
* **matrix:** log in on the first notification so a failed login is reported and retried ([#305](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/305)) ([e1ce128](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e1ce128f3d2fdd9e70057082a32addf4af4e532d))
* **matrix:** recognise the migration template's ROOM and PASSWORD placeholders ([e1ce128](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e1ce128f3d2fdd9e70057082a32addf4af4e532d))
* **runner:** reject invalid TCPM_CONFIG_RELOAD_SECONDS values before startup ([#299](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/299)) ([e9a5173](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e9a5173e9ea00be88d912ff1677934538c70902f))
* **utils:** probe several hosts without changing the global socket timeout ([#300](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/300)) ([0eaf967](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0eaf967909c1d94284841b9ae9763a39121a0d86))
* **watch:** warn once per streamer while its spade URL is missing ([#319](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/319)) ([2b435ad](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2b435ad905e4888b017b7b0c1a153a2c26f4ab47))
* **websocket:** abort a stale websocket before closing it, so a half-open connection can't block the reconnect ([d25ee30](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d25ee30ce7fffcab3a963cbfd876bb22aa24615e))
* **websocket:** treat send timeouts and socket errors as a closed connection, so a failed PING triggers a reconnect ([d25ee30](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d25ee30ce7fffcab3a963cbfd876bb22aa24615e))
* **windows:** create a missing Run key when turning autostart on, and remove the installer's shortcut when turning it off without one ([263d574](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/263d574c063e0c45df3c96476514feb3a8f525c5))
* **windows:** find the installer's shortcut in the Startup folder Windows reports, so a redirected folder works ([263d574](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/263d574c063e0c45df3c96476514feb3a8f525c5))
* **windows:** prevent a second miner start and reconcile the two autostart methods ([#307](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/307)) ([263d574](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/263d574c063e0c45df3c96476514feb3a8f525c5))
* **windows:** send the dashboard readiness probe directly, never through a system proxy ([263d574](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/263d574c063e0c45df3c96476514feb3a8f525c5))
* **windows:** show the window when it starts minimized but the tray icon is unavailable ([263d574](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/263d574c063e0c45df3c96476514feb3a8f525c5))
* **windows:** treat a shell prefs file that is not a JSON object as empty ([263d574](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/263d574c063e0c45df3c96476514feb3a8f525c5))


### Documentation

* **agents:** add CLAUDE.md and scoped agent guidance for the package, tests and workflows ([#314](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/314)) ([8cb80e2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8cb80e22bb7b0568e1d05843deec92cbab5aaa7c))

## [3.21.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.20.0...3.21.0) (2026-11-14)


### Features

* **auth:** add an opt-in Android app login for full Drops data ([#255](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/255)) ([acf3971](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/acf3971c17e274efe54d5226756883f967b449d4))
* **chat:** notify on gifted subs and optionally thank the gifter ([#248](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/248)) ([b8f634e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b8f634ede03d5071c2daf4efb8ea9119a55e31cd))
* **docker:** include the optional Apprise package in the Docker image ([dd339f9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dd339f9717f35114a4cf4847c23c8e0c170c6eb2))
* **drops:** claim drops as soon as PubSub reports them claimable ([#287](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/287)) ([af2c325](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/af2c325254ba1a81b0d574fcf5d446a0deaf1389))
* **drops:** let TCPM_DROPS_GIST_URL and TCPM_BADGES_GIST_URL override the gist URLs ([#293](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/293)) ([e3e7d87](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e3e7d8730980fb24a2f4b536e1cf151af80c6fe7))
* **drops:** read more pages of the Drops directory for category discovery ([#250](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/250)) ([5f76583](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5f76583404123dd681fa181eba79acde5cf461db)), closes [#211](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/211)
* **notifications:** add an Apprise notifier ([#258](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/258)) ([dd339f9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dd339f9717f35114a4cf4847c23c8e0c170c6eb2)), closes [#123](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/123)
* **notifications:** let the Apprise title name the event ([dd339f9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dd339f9717f35114a4cf4847c23c8e0c170c6eb2))
* **supervisor:** add an optional cross-platform supervisor for source checkouts ([#289](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/289)) ([1b30f0e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1b30f0ea039e07b1bbc956951187b3b0d33c3e56))


### Bug Fixes

* **auth:** give Docker users workable Android login steps ([#256](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/256)) ([684504e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/684504e24e2ac69d67f64e8f6b2655ea33371123))
* **auth:** handle malformed Android login inputs and validation responses ([#320](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/320)) ([1d12691](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1d12691badb673472ffb34eae6cee16550794bdc))
* **auth:** show and color the Android login's messages ([#257](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/257)) ([1d996ae](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1d996aecf19414b10aa670b69ed6d18de6e2540d))
* **badges:** refetch the Drops gist on every badge catalog sync ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* **chat:** keep gift-sub thank-yous within IRC limits and template fallback ([#254](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/254)) ([8dd4d82](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8dd4d82a755334b9eb1bd0beb501d8091d571813))
* **chat:** require TLS 1.2 or newer for Twitch IRC ([#249](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/249)) ([1ccc051](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1ccc05101f1ee6794ac36db60132adcbb6ae58c3))
* **config:** keep a reloaded streamer that another source already tracks ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* **config:** keep config.py valid when the dashboard adds a setting ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* **config:** load configs saved with a UTF-8 BOM and recover from the newest backup ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* **config:** show Email's STARTTLS default so saving the form keeps it on ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* **config:** strip a current-version BOM without requiring a migration backup ([#323](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/323)) ([a29e244](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a29e244bf7ba5280766fc89f9eb824965cf85e66)), closes [#283](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/283)
* **dashboard:** accept non-ASCII analytics usernames and passwords ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* **drops:** count a null Drops dashboard as unavailable under the Android login ([#259](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/259)) ([4960582](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4960582d4828376a0e492b3b6ef7892a47347331)), closes [#228](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/228)
* **drops:** escape dots in the Twitch settings-script URL pattern ([1ccc051](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1ccc05101f1ee6794ac36db60132adcbb6ae58c3))
* **drops:** keep campaigns and retry soon when a campaign refresh fails ([#276](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/276)) ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* **drops:** name the MinerRewardCampaignsRaw query so Twitch runs it ([#297](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/297)) ([092aa67](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/092aa6743632f9d4b783e425e55cccfd9bc30c00)), closes [#296](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/296)
* **drops:** reject Drops and badge gists with an unsupported version ([#292](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/292)) ([d59e449](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d59e449e54b3b92e6309b71cb5b1750a73d2216a))
* **drops:** skip inventory drops with a null self while claiming ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* **gql:** resend a query as raw text when Twitch rejects its persisted hash ([#288](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/288)) ([5a70f24](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5a70f249776be01c6e7bc9b5e84cb90afd6e7f6f))
* **pubsub:** keep the OAuth token out of logged LISTEN requests ([#322](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/322)) ([3e77e23](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3e77e23259fe3f5d396dab91680a19f142bd1ce9)), closes [#321](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/321)
* **pubsub:** make fallback message timestamps parseable ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* replace deprecated datetime.utcnow() and close leaked test resources ([#290](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/290)) ([47b2342](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/47b2342b2653bda9e7d34b287592e2bf163fe3b8))
* **runner:** relaunch with the original -m command after a token restart ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))
* **security:** resolve CodeQL overlapping-range and error-exposure alerts ([#252](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/252)) ([a151848](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a1518486558ec98eeb4fdb6de72c00ac80be0767))
* **supervisor:** apply systemd changes when reinstalling jobs ([#295](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/295)) ([62de8d2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/62de8d2e12f5f21623898ce7dd3a8a76c02b09ca))
* **watch:** retry a missing spade URL instead of aborting minute-watched events ([cdbc9d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cdbc9d6e5453edb16497b607b43d8b6a68d2602e))


### Documentation

* **agents:** point to the manifest for the current version ([#277](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/277)) ([539ca1b](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/539ca1bf96834f3d3e7cf220e5cbf512422bdcb9))
* **readme:** move reference material into docs/ and keep the README to getting started ([#291](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/291)) ([f236697](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f236697d9948a0257eba4e1e89d8ab76695b9c5a))

## [3.20.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.19.6...3.20.0) (2026-11-10)


### Features

* **drops:** read channel campaigns from DropChannelCampaignsProgress ([#231](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/231)) ([7d7faf0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7d7faf0fc45772594ea059dea3cc28347a6881f1))
* **drops:** recognize subscription-gated drops from requiredSubs ([#221](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/221)) ([271b211](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/271b21178c6343f0cef0a015cae69dd9025467ca))
* **drops:** show sitewide and subscription requirements in drop-check debug logs ([#221](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/221)) ([271b211](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/271b21178c6343f0cef0a015cae69dd9025467ca))
* **drops:** show Twitch's requirement text in drop-check logs ([#227](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/227)) ([e4b68de](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e4b68de69239dfc483a055b3561441a334380afa)), closes [#217](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/217)
* **drops:** skip channel campaigns Twitch marks as having no watch-time requirement ([#221](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/221)) ([271b211](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/271b21178c6343f0cef0a015cae69dd9025467ca))
* **logging:** let ColorPalette colour the watch status line ([b6823f6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b6823f62acfa42e8f5bbdd0904a71b8dc92421e2))
* **logging:** log the watch status line only when it changes ([#215](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/215)) ([b6823f6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b6823f62acfa42e8f5bbdd0904a71b8dc92421e2)), closes [#214](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/214)
* **notifications:** add DROP_LINK_REQUIRED event and daily-report section for Drops waiting on a linked game account ([e8f8f77](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e8f8f776e3ed67f1cf0c87d2edce28484d9565ca))


### Bug Fixes

* **analytics:** keep the letters of ".json" in streamer names on /json_all ([#238](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/238)) ([68beb12](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/68beb12bc9b35d826a780c86a07e9e7968851ef3))
* **categories:** don't reject a pinned category streamer missing from a partial Drops directory ([1717ca4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1717ca4d91363104a3df4c36e6c4a2f4f0d33180))
* **categories:** key a category given by Twitch's slug by its game name ([#213](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/213)) ([52cf3ab](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/52cf3aba8f3ca97ecd6ad8903fa50b54bc7c678b))
* **deps:** update dependencies and patch 59 security advisories ([#247](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/247)) ([dfaf2cb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dfaf2cb1497b1f93b8e5cf2d5367c89a6b7ff6d1))
* **drops:** compare campaign and drop windows against UTC ([#237](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/237)) ([d2acbfa](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d2acbfa03394426696f47990a463608a0fefa0a3))
* **drops:** keep the gist's all-channel campaigns on channels that list another one ([#222](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/222)) ([5cd567b](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5cd567ba42a018d51ac97e9c732ae3812f5e26e2))
* **drops:** log a campaign whose game has no displayName ([#219](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/219)) ([1e7cada](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1e7cada6f15108bd17b0693ba37ffc7aaabd02c2)), closes [#210](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/210)
* **drops:** query the Drops directory with Twitch's category slug ([#212](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/212)) ([1717ca4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1717ca4d91363104a3df4c36e6c4a2f4f0d33180)), closes [#210](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/210)
* **drops:** stop re-claiming drops whose game account isn't linked ([#208](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/208)) ([e8f8f77](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e8f8f776e3ed67f1cf0c87d2edce28484d9565ca)), closes [#207](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/207)
* **drops:** stop treating a subscription-only channel campaign as a zero-minute badge ([#221](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/221)) ([271b211](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/271b21178c6343f0cef0a015cae69dd9025467ca))
* **drops:** trust the gist's all-channels scope for campaigns Twitch reports ([#220](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/220)) ([5424266](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5424266a4c2d4fd5eadf561e7af3c9e0ad6345bd)), closes [#210](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/210)
* **drops:** warn when Twitch withholds campaign details from the TV login ([#230](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/230)) ([11830df](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/11830df9d95539e73bb9c16b6d49854deadbdbbd))
* **gql:** use Twitch's current DropsHighlightService_AvailableDrops hash ([#218](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/218)) ([f150986](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f15098682c9f17e24f9606d27098fdde105981bd))
* **logging:** give the watch status line its own WATCH_STATUS palette colour ([#216](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/216)) ([1bfc8d4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1bfc8d4df03919548d8dbdb7dcf5e11e49484dee))
* **logging:** keep the watch status line green with colored=False ([#216](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/216)) ([1bfc8d4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1bfc8d4df03919548d8dbdb7dcf5e11e49484dee))
* **tools:** send the channel ID as DropCampaignDetails channelLogin in the drops probe ([#234](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/234)) ([8f5460d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8f5460dd779a109cf1a9c58f291b2ecfdbed8d9f)), closes [#224](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/224)
* **ws:** close a reconnection's replacement socket on shutdown ([#239](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/239)) ([7b60f53](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7b60f53587cc21c753d6654ce5814e4b726bb192)), closes [#170](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/170)
* **ws:** stop a socket force-closed before run_forever starts ([#246](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/246)) ([84ecc0e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/84ecc0e5356601b06fbb43d18be5313cc517a0ac))


### Performance Improvements

* **drops:** stop querying channel campaign progress once its hash is retired ([#232](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/232)) ([257d6ca](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/257d6cad61ee87be12b92e7edc4b9328a804f6b6))

## [3.19.6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.19.5...3.19.6) (2026-11-01)


### Bug Fixes

* **drops:** keep allow-listed channels without Drops enabled from filling a mixed game's limit ([#196](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/196)) ([ebcb132](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ebcb132d18254f5254e7a546fd34f15117476189))
* **drops:** treat a campaign with an unknown channel list the same way everywhere ([#197](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/197)) ([9dc50b5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9dc50b50c627f79b88bce6e4757e3d7778d51f35))
* **report:** keep daily report progress across miner restarts ([#201](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/201)) ([811c1cf](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/811c1cfe4c230583827f2f87cfbf36b29ac9b33e))
* **ws:** keep PubSub messages on their own streamer when the streamer list changes ([#203](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/203)) ([c96957d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/c96957dc89b6f8e3d521a6dba85e29688cfb6709)), closes [#170](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/170)


### Documentation

* **readme:** note that daily-report progress survives restarts ([#205](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/205)) ([7f4b5f2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7f4b5f28578805ec5b29b542ebce6a256935f4a1))

## [3.19.5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.19.4...3.19.5) (2026-10-28)


### Bug Fixes

* **categories:** treat Helix connection errors, timeouts, 401/403, 429 and 5xx as failed lookups; only 400/404/410/422 count as an empty answer ([1ea62d7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1ea62d7b5ef9d2d27d5f2a97a6de2e015cfc4193))
* **ci:** allow release issue labeling after fork PR merges ([#183](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/183)) ([1de67a2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1de67a2873aa98f89464e77f094cb041b0982da9))
* **discord:** split notifications longer than Discord's 2,000-character limit ([#188](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/188)) ([79be059](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79be059d4352245429d6f728c9fc3eb2c8d34ac4)), closes [#176](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/176)
* **drops:** accept a running same-game badge as proof that game-wide Drops apply ([#187](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/187)) ([c211c7c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/c211c7cbe6f067a4a47c87c7edcfd661582d3d14))
* **drops:** keep badge Drop channels of a game whose lookup failed for up to 12 checks (about an hour), while games that were checked still retire stale channels ([1ea62d7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1ea62d7b5ef9d2d27d5f2a97a6de2e015cfc4193))
* **drops:** keep category streamers when fetching live channels fails ([#190](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/190)) ([1ea62d7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1ea62d7b5ef9d2d27d5f2a97a6de2e015cfc4193)), closes [#175](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/175)
* **drops:** keep category streamers when the drops dashboard fails and no other source reports a campaign, and carry each campaign's channel allow-list through the outage until the campaign ends ([1ea62d7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1ea62d7b5ef9d2d27d5f2a97a6de2e015cfc4193))
* **drops:** keep the current Drops pick when its own live check fails, for one refresh, beside the channels confirmed live ([1ea62d7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1ea62d7b5ef9d2d27d5f2a97a6de2e015cfc4193))
* **drops:** mine all-channel campaigns when the game also has a restricted one ([#185](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/185)) ([8d0d7c7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8d0d7c7f51ac0df76fe964fc0ed2bf960e305ae1))
* **drops:** skip allow-list entries that cannot be Twitch logins so one cannot make Helix reject a whole batch of 100 channels ([1ea62d7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1ea62d7b5ef9d2d27d5f2a97a6de2e015cfc4193))
* **drops:** stop treating a failed drops inventory as no completed badge campaigns ([#189](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/189)) ([04d7d1f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/04d7d1fcece692d4d298ac8333fee7f93e2dd466)), closes [#179](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/179)
* **drops:** stop watching a discovered channel for a Drop a followed channel already earns ([#182](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/182)) ([cb8ded8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cb8ded89645a0fef12d7366f90c16e8470092ff3))
* **pushover:** split notifications longer than Pushover's 1,024-character limit ([#188](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/188)) ([2a3a8c9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2a3a8c9ac0805bea9c181f717f1ddd1d33c6050e))
* **telegram:** split notifications longer than Telegram's 4,096-character limit ([79be059](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79be059d4352245429d6f728c9fc3eb2c8d34ac4))

## [3.19.4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.19.3...3.19.4) (2026-10-25)


### Bug Fixes

* **ci:** build Windows executables with the workflow's Python ([#173](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/173)) ([68d89bf](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/68d89bf1a1fb2a79c55825d6f6e35a70d4768158))
* **drops:** keep category streamers when the drops inventory fails to load ([#177](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/177)) ([600fb06](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/600fb06fb9482e1853dffed2ed0e14dd65c0621f))
* exit instead of leaving a zombie process when the main loop crashes ([f6fc481](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f6fc481fa5c1ff626f1cf872ee54c640f34af4bb))
* exit instead of leaving a zombie process when the main loop crashes ([f6fc481](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f6fc481fa5c1ff626f1cf872ee54c640f34af4bb))
* keep the main loop alive when streamers are retired mid-iteration ([#171](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/171)) ([f6fc481](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f6fc481fa5c1ff626f1cf872ee54c640f34af4bb)), closes [#169](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/169)
* retry failed main loop passes instead of stopping the miner ([f6fc481](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f6fc481fa5c1ff626f1cf872ee54c640f34af4bb))
* **websocket:** skip reconnecting a websocket retired while it slept ([f6fc481](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f6fc481fa5c1ff626f1cf872ee54c640f34af4bb))

## [3.19.3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.19.2...3.19.3) (2026-10-16)


### Bug Fixes

* **drops:** send drop-status alerts to every notifier as one summary ([#168](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/168)) ([59f06c4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/59f06c4d6020e192935f4cbd4f41fabed7ae6e02))
* **drops:** stop console-only status lines from reaching Pushover and email ([59f06c4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/59f06c4d6020e192935f4cbd4f41fabed7ae6e02))
* **logger:** flush queued notifications on every exit without hanging shutdown ([59f06c4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/59f06c4d6020e192935f4cbd4f41fabed7ae6e02))
* **logger:** keep notifications independent of the console formatter ([#166](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/166)) ([94d8f68](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/94d8f68e9fd4a537f0dc1b2c0364531700888281))
* **logger:** report why a notification could not be delivered ([#166](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/166)) ([94d8f68](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/94d8f68e9fd4a537f0dc1b2c0364531700888281))
* **logger:** stop console_level from silencing notifications ([#166](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/166)) ([94d8f68](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/94d8f68e9fd4a537f0dc1b2c0364531700888281))
* **logger:** stop one failing notifier from blocking the others ([#166](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/166)) ([94d8f68](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/94d8f68e9fd4a537f0dc1b2c0364531700888281))
* **logger:** word delivery warnings clearly and report each outage once ([59f06c4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/59f06c4d6020e192935f4cbd4f41fabed7ae6e02))

## [3.19.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.19.1...3.19.2) (2026-10-15)


### Bug Fixes

* **drops:** keep the badge Drop holder across badge checks ([#161](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/161)) ([3fb0c30](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3fb0c30930a56e4d6baa078224e1f3a441f93e36)), closes [#160](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/160)
* **drops:** rule out channels whose advertised drops are finished ([#164](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/164)) ([2282800](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/22828006330b031e78279bfb6055fcbec0b551bf))

## [3.19.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.19.0...3.19.1) (2026-10-15)


### Bug Fixes

* **drops:** check time left on fallback channel verdicts ([#155](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/155)) ([f40f58a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f40f58a4e72327a5a6c6b483646c864a55c09f7d))
* **drops:** count inventory progress when checking a channel's campaigns ([221252e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/221252e0f4565e6f87b24b04e6375b4c0dd31fbf))
* **drops:** keep per-channel ineligibility across category refreshes ([#145](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/145)) ([221252e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/221252e0f4565e6f87b24b04e6375b4c0dd31fbf)), closes [#144](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/144)
* **drops:** keep the current Drops pick across category refreshes ([#154](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/154)) ([fe878c0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/fe878c0e9ec5cb63b48d7e4a31461cc22566e7c1))
* **drops:** log skipped accepted claims at debug level ([#159](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/159)) ([5a8fecf](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5a8fecf586fb8dbd556684a77551e7d197bbc874))
* **drops:** report the held Drops pick in the "watching for drops" label ([221252e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/221252e0f4565e6f87b24b04e6375b4c0dd31fbf))
* **drops:** report the held Drops pick in the "watching for drops" label ([221252e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/221252e0f4565e6f87b24b04e6375b4c0dd31fbf))
* **drops:** rule out wildcard channels whose campaign query keeps failing ([#156](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/156)) ([0bab224](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0bab2243ffd7c85a108216884404b1cd4e2d72f7))
* **drops:** stop re-claiming drops Twitch already accepted ([#153](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/153)) ([9d84dba](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9d84dbaf16dffed46e4592192bb4b54264a34fe2))

## [3.19.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.18.1...3.19.0) (2026-10-11)


### Features

* **drops:** add category_drops_override_streamers and one Drops stream across all sources ([b8b0f10](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b8b0f108615e6bd84712508ae1dc098455516718))


### Bug Fixes

* **badges:** stop retiring badge streamers from briefly looking configured ([3fcd55e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3fcd55efb1a7a30554205776fbce160f06ef0b5c))
* **category:** stop retiring category streamers from briefly looking configured ([3fcd55e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3fcd55efb1a7a30554205776fbce160f06ef0b5c))
* **drops:** never watch a badge stream alongside the category Drops pick ([#140](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/140)) ([b8b0f10](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b8b0f108615e6bd84712508ae1dc098455516718))
* **gql:** refresh stale PlaybackAccessToken persisted query ([3fcd55e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3fcd55efb1a7a30554205776fbce160f06ef0b5c))
* **logger:** redact signed Twitch playback URLs from all log output ([3fcd55e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3fcd55efb1a7a30554205776fbce160f06ef0b5c))
* request HLS media segments so Twitch counts watch time ([#142](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/142)) ([3fcd55e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3fcd55efb1a7a30554205776fbce160f06ef0b5c)), closes [#141](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/141)

## [3.18.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.18.0...3.18.1) (2026-09-30)


### Bug Fixes

* **drops:** stop assigning per-streamer campaigns to unrelated channels ([#138](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/138)) ([6eb6c65](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6eb6c6523be900746b55f6457d369947a835a82a))

## [3.18.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.17.1...3.18.0) (2026-09-29)


### Documentation

* **changelog:** restore missing 3.17.1 entries from [#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127) ([#136](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/136)) ([c4eed23](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/c4eed2385332c97775203c284531a9d4621d3500))

## [3.17.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.17.0...3.17.1) (2026-09-29)


### Features

* **analytics:** default new dashboard configs to port 54455 instead of 5000 ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **dashboard:** add Logs and Settings tabs, refresh without restarting, and an in-page streamer removal dialog ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **windows:** add minimize-to-tray, start-on-login, and single-instance enforcement ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **windows:** add Standard and Portable exe builds with legacy-data migration and an in-app Twitch sign-in dialog ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **windows:** embed the analytics dashboard in a native desktop shell with Dashboard and Console tabs ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **windows:** show the build commit hash at startup and in the dashboard footer ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))


### Bug Fixes

* **analytics:** serve dashboard static assets without authentication ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **config:** validate analytics assignment before enabling the dashboard ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **dashboard:** stop numeric and legacy-named streamers from breaking remove, reorder, and save ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **drops:** cap badge-campaign streamers at one watch slot ([#134](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/134)) ([0f72cb2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0f72cb218140da08bc7981ec6a93af055c213ca4))
* **drops:** detect wildcard campaigns, stop streak churn on discovered channels, and stabilize drop picks ([#126](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/126)) ([d9d4395](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d9d4395869b31163193c7a959c746fe76cf3e6dd))
* **drops:** filter in-progress drop feasibility by channel eligibility ([#132](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/132)) ([90bf429](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/90bf429cc16fd4bab82e71f41211801503228335))
* **drops:** filter per-channel campaigns by current watchability and exclude known reward campaigns ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **drops:** honor user-configured source_priority for the shared discovered-Drops slot ([#129](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/129)) ([9bc978d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9bc978da4212f703d233fe2f54eb062ffa633d55))
* **drops:** let a real challenger deadline break an indefinite hold ([#131](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/131)) ([1cad3f7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1cad3f716adefb9254d7b5ff58fbe0ca5e488520))
* **drops:** log claim_drop rejection reasons and stop double-claiming ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **drops:** recognize completedRewardCampaigns in gist fallback completion checks ([#130](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/130)) ([f55e8c2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f55e8c233f7288e7f606576c21ff41abd189efc0))
* **drops:** recognize earned badges despite Roman/Arabic numeral mismatches ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **drops:** scope Twitch campaign authority to the campaigns it reports ([#135](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/135)) ([1d61cfd](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1d61cfd542758709503f5010285082ff1764ac43))
* **drops:** stop purchase-gated reward campaigns from blocking watch-time drops ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **drops:** stop wildcard external additions from being zeroed every cycle ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **shutdown:** bound the streamer mutex wait so shutdown cannot hang ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))
* **streamer:** stop badge streamers acting as category streamers and rank overlapping tiers by source priority ([#133](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/133)) ([5c2627f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5c2627f15c22789494cdf4e66616ce65871d14c3))
* **windows:** keep mining alive when the desktop shell fails ([#127](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/127)) ([b9d9631](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9d9631f9d1727ba8f3231ce170731c448695a05))

## [3.17.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.16.2...3.17.0) (2026-09-04)


### Features

* **analytics:** show current watch status on dashboard ([#95](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/95)) ([#122](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/122)) ([152fbf5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/152fbf5f1a15852131973f0bd0ec7cfe6b5a1bc4))


### Bug Fixes

* **badges:** ignore owned and non-watch badge rewards ([282766d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/282766d94a841f23c3858c9262a07cc646d6ed44))
* **drops:** recognize already-earned badge Drop campaigns via completed inventory ([#121](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/121)) ([9e329ec](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9e329ec9ea823f8736878d12bc7dc32b43806f1d))


### Performance Improvements

* **analytics:** replace Flask dev server with waitress and cache heavy JSON endpoints ([#118](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/118)) ([af34ef5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/af34ef511c01354dfb6b9a1330006ac6094d72ab))

## [3.16.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.16.1...3.16.2) (2026-09-02)


### Bug Fixes

* **drops:** don't claim drops for a game with zero known campaigns ([#115](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/115)) ([605d89d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/605d89d4d63365576a3f66d0d6dbdf94ed6887a9))

## [3.16.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.16.0...3.16.1) (2026-08-29)


### Bug Fixes

* **drops:** don't clobber campaign-restricted channel eligibility on empty channel query ([#112](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/112)) ([bfe3b89](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bfe3b89cd3f29606cd81d387c612b194acce0246))

## [3.16.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.15.2...3.16.0) (2026-08-27)


### Features

* **chat:** prefer TLS for IRC chat, falling back to plaintext ([a58ded5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a58ded509f5dd6f722494cb5d6e23626eedffeb3))


### Bug Fixes

* **analytics:** dedupe drops-by-category dashboard rows on drop_id alone ([eda1604](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/eda1604b211ff246a1ff3ba678a2fb4d3803b625))
* **betting:** use combined outcome totals on 3+ option predictions ([a58ded5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a58ded509f5dd6f722494cb5d6e23626eedffeb3))
* **chat:** stop spamming errors when IRC chat thread is stopped ([#111](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/111)) ([a7246fa](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a7246fa55746bf2886b3ab74b13d0c649b17dce9))
* **drops:** avoid misleading "Online for &lt;game&gt; drops" status messages ([eda1604](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/eda1604b211ff246a1ff3ba678a2fb4d3803b625))
* **drops:** drop apostrophes in __slugify instead of hyphenating them ([eda1604](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/eda1604b211ff246a1ff3ba678a2fb4d3803b625))
* **drops:** prune stale games/campaigns from the badge catalog ([a58ded5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a58ded509f5dd6f722494cb5d6e23626eedffeb3))
* **drops:** refresh category eligibility for all online streamers, not just watched ones ([#105](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/105)) ([eda1604](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/eda1604b211ff246a1ff3ba678a2fb4d3803b625))
* **gui:** correct word order for game names with leading digits in Drops tab ([#108](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/108)) ([fab4560](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/fab456018f0c346ec532f0864426ea459ab219bf))
* **logger:** fix dead timezone-none check for per-run log filenames ([a58ded5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a58ded509f5dd6f722494cb5d6e23626eedffeb3))
* **login:** stop device-code polling from hanging forever ([#107](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/107)) ([a58ded5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a58ded509f5dd6f722494cb5d6e23626eedffeb3))
* **shutdown:** bound minute-watcher/sync-campaigns join on Ctrl+C ([a58ded5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a58ded509f5dd6f722494cb5d6e23626eedffeb3))
* **startup:** retry once when initial streamer bootstrap hits a GQL RetryError ([#110](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/110)) ([fd4cb7a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/fd4cb7af5f4523fe67623f2f92380701dbea67df))
* **twitch:** harden minute-watcher and eligibility cache against crashes and races ([a58ded5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a58ded509f5dd6f722494cb5d6e23626eedffeb3))
* **watch:** retry once on connection error sending minute watched ([#109](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/109)) ([f255270](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f255270339af40f65ab4760ea6fe824165c88f08))
* **websocket:** make reconnection check-and-set atomic ([a58ded5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a58ded509f5dd6f722494cb5d6e23626eedffeb3))

## [3.15.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.15.1...3.15.2) (2026-08-15)


### Bug Fixes

* **drops:** always pick the soonest-expiring category campaign ([#103](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/103)) ([07fb863](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/07fb863bd95ba79301654ebf57388f5e07f7e731))

## [3.15.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.15.0...3.15.1) (2026-08-14)


### Bug Fixes

* **categories:** order campaigns by deadline ([#99](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/99)) ([7320d7c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7320d7ca1f30e158a63b89b7c9d7837b9a65ab72))
* **drops:** preserve fallback category eligibility ([7320d7c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7320d7ca1f30e158a63b89b7c9d7837b9a65ab72))
* **gql:** throttle channel points startup requests ([#101](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/101)) ([3e3180f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3e3180fc29b7f6c0308dc33b8599a1a309ecdb33))

## [3.15.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.14.2...3.15.0) (2026-08-14)


### Features

* **config:** use config.py as the canonical dashboard configuration ([7d2f137](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7d2f137389ea2359869bce19428d097de0d37d4e))


### Bug Fixes

* **categories:** preserve points-only forced streams ([bcd7345](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bcd7345f6f212c8792ed487fb2a6bcb6816e5823))
* **config:** preserve imports for dashboard-generated expressions ([7d2f137](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7d2f137389ea2359869bce19428d097de0d37d4e))
* **drops:** enforce campaign eligibility, priority, and stall rotation ([#96](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/96)) ([bcd7345](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bcd7345f6f212c8792ed487fb2a6bcb6816e5823))
* **drops:** include game names in deadline logs ([bcd7345](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bcd7345f6f212c8792ed487fb2a6bcb6816e5823))
* **drops:** match reused rewards to campaign windows ([bcd7345](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bcd7345f6f212c8792ed487fb2a6bcb6816e5823))
* **watching:** prioritize active drops across streamer sources ([bcd7345](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bcd7345f6f212c8792ed487fb2a6bcb6816e5823))


### Performance Improvements

* **config:** migrate legacy streamer settings in one rewrite ([7d2f137](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7d2f137389ea2359869bce19428d097de0d37d4e))
* **watching:** precompute streamer source groups ([bcd7345](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bcd7345f6f212c8792ed487fb2a6bcb6816e5823))


### Documentation

* **drops:** clarify campaign inventory merging ([bcd7345](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bcd7345f6f212c8792ed487fb2a6bcb6816e5823))

## [3.14.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.14.1...3.14.2) (2026-08-12)


### Bug Fixes

* **categories:** apply refreshed streamer priority ([#93](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/93)) ([2552623](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/255262369b753c9a491c4695bf79cc0ca496fb74))
* **drops:** trust completed inventory campaigns ([2552623](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/255262369b753c9a491c4695bf79cc0ca496fb74))

## [3.14.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.14.0...3.14.1) (2026-08-12)

Category Drops mining now prioritizes active, incomplete campaigns confirmed by
the authenticated Twitch inventory over campaigns found only in the external
fallback index. Fallback campaigns remain available for games Twitch has not
exposed to the account, without displacing verified campaign progress.


### Bug Fixes

* **categories:** recognize localized Drops tags ([#89](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/89)) ([1bcb560](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1bcb5606ed59fc305932e757b71467ef759c63b6))
* **categories:** retire stale discovered streamers ([#91](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/91)) ([5933e34](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5933e348563f01ac58fbe6b18860df799698d816))
* **categories:** stop category pagination at the Drops directory result count ([1bcb560](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1bcb5606ed59fc305932e757b71467ef759c63b6))
* **categories:** trust restricted campaign channel allowlists ([1bcb560](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1bcb5606ed59fc305932e757b71467ef759c63b6))
* **drops:** prioritize inventory campaigns ([#92](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/92)) ([f48bf54](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f48bf544a3741c248533d71692d8b8b247e3a009))
* **logging:** distinguish eligible streams from the configured selection limit ([1bcb560](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1bcb5606ed59fc305932e757b71467ef759c63b6))

## [3.14.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.13.5...3.14.0) (2026-08-10)


### Features

* **logging:** add configurable daily log rotation ([#86](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/86)) ([5bf9143](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5bf914321665aba3c9d0382bbec2c62c2087738c))


### Bug Fixes

* **drops:** recognize awarded fallback rewards ([#87](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/87)) ([5e17feb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5e17febb30f267d27bc4ed0571687beb438b0ee7))

## [3.13.5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.13.4...3.13.5) (2026-08-10)


### Bug Fixes

* **drops:** prevent completed fallback resurrection ([#84](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/84)) ([7be8e29](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7be8e29879ced6ff14dc742bbd341a46b40bbaca))

## [3.13.4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.13.3...3.13.4) (2026-08-10)


### Bug Fixes

* **drops:** retire completed campaign monitors ([#82](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/82)) ([4956ec5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4956ec58742996418d43fe8b5efe54ae4f7c4d50))
* **pubsub:** reuse websocket capacity across streamer churn ([80cdaf5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/80cdaf5beb32ab768676e107d598063b107c8abc))

## [3.13.3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.13.2...3.13.3) (2026-08-09)


### Bug Fixes

* **drops:** prevent stale fallback categories ([#79](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/79)) ([5f3f3b7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5f3f3b70c168cc7f6ef95623b869da596c269af6))

## [3.13.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.13.1...3.13.2) (2026-08-09)


### Bug Fixes

* **drops:** correct fallback campaign eligibility ([#77](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/pull/77)) ([7d945cc](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7d945cccf0a570ab02360924b32d0173613bdf07))

## [3.13.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.13.0...3.13.1) (2026-08-08)


### Bug Fixes

* **windows:** restore Inno Setup compiler compatibility ([1918831](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1918831075912d57912fc7de3e289ddb363e8fe4))

## [3.13.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.12.0...3.13.0) (2026-08-07)


### Features

* **installer:** prefill initial configuration options and link documentation ([1f6cee1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1f6cee1c813e6f31f586003243d44b673e0c0e5e))
* **installer:** publish a per-user Windows installer ([1f6cee1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1f6cee1c813e6f31f586003243d44b673e0c0e5e))
* **windows:** add installer and guided first-run setup ([#73](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/73)) ([1f6cee1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1f6cee1c813e6f31f586003243d44b673e0c0e5e))


### Bug Fixes

* **windows:** pause after creating the first-run configuration ([1f6cee1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1f6cee1c813e6f31f586003243d44b673e0c0e5e))

## [3.12.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.11.1...3.12.0) (2026-08-06)


### Features

* add message_thread_id support for Telegram notifications ([#70](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/70)) ([0e3a1a0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0e3a1a03a4fb706b84ebce21c04f6bfd50e30e7b))
* add Windows installer release artifact ([#71](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/71)) ([b9de9ed](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b9de9edab6ae037e2365376cdb47a6115222f0a4))


### Bug Fixes

* **config:** restrict nullable notification field ([0e3a1a0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0e3a1a03a4fb706b84ebce21c04f6bfd50e30e7b))
* **web:** preserve cleared Telegram topic IDs ([0e3a1a0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0e3a1a03a4fb706b84ebce21c04f6bfd50e30e7b))
* **web:** support Telegram topic IDs in dashboard ([0e3a1a0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0e3a1a03a4fb706b84ebce21c04f6bfd50e30e7b))

## [3.11.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.11.0...3.11.1) (2026-07-31)


### Bug Fixes

* **drops:** advance after earning badge drops ([#68](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/68)) ([039e77a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/039e77adc93c82f5d4719d756ee3f83bccbbb0cd))
* **drops:** preserve badge inventory baseline after transient refresh failures ([039e77a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/039e77adc93c82f5d4719d756ee3f83bccbbb0cd))

## [3.11.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.10.1...3.11.0) (2026-07-27)


### Features

* add ntfy notification support ([#66](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/66)) ([c97301e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/c97301ee96e8839af70d4565a0921d13fca26b06))


### Bug Fixes

* **drops:** recognize campaign-qualified badge rewards ([#64](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/64)) ([21bf277](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/21bf277d61b5c5dff778ac94ee5c74d22fd3e0af))
* follow raids only from watched streams ([#67](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/67)) ([298c830](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/298c830db77f400e3bc05991c20b14a478dbb0b0))
* **logging:** honor boolean notification skip flags consistently ([c97301e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/c97301ee96e8839af70d4565a0921d13fca26b06))

## [3.10.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.10.0...3.10.1) (2026-07-26)


### Bug Fixes

* **analytics:** correct points chart month labels ([#62](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/62)) ([9248543](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9248543613566b354d20361975b99d90b5062ef5))

## [3.10.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.9.1...3.10.0) (2026-07-25)


### Features

* **reports:** improve Drop progress details ([#60](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/60)) ([d076e03](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d076e03f207ee0536b08e84159e14ad9cd768f6a))


### Bug Fixes

* **reports:** ignore zero-watch captured drops ([d076e03](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d076e03f207ee0536b08e84159e14ad9cd768f6a))
* **web:** handle EBUSY for bind-mounted config files ([3b3ee6c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3b3ee6cc6e13712c877bb5ec1a44c280edbc9948))
* **web:** persist category edits to config.py ([#59](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/59)) ([3b3ee6c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3b3ee6cc6e13712c877bb5ec1a44c280edbc9948))

## [3.9.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.9.0...3.9.1) (2026-07-24)


### Bug Fixes

* **release:** publish artifacts for every release ([#57](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/57)) ([8d109f3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8d109f34e9c2a4a4f02b7e1dfbd6759f403a4326)), closes [#54](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/54)

## [3.9.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.8.1...3.9.0) (2026-07-24)


### Features

* close linked issues after release ([#55](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/55)) ([6681260](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/668126060a8b6038ba1e293dcab1e04a604bb94e)), closes [#51](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/51)

## [3.8.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.8.0...3.8.1) (2026-07-24)


### Bug Fixes

* **drops:** handle zero required watch time ([#51](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/51)) ([9648a31](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9648a31d7b45e973e048dc2a8a22e3f5fda3c4ee))


### Documentation

* **docker:** add Compose and Docker CLI setup instructions ([af87cb0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/af87cb0935cc34da4b4c77a1e3eeec4854b438b5))
* expand notifications and usage guide ([#53](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/53)) ([af87cb0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/af87cb0935cc34da4b4c77a1e3eeec4854b438b5))
* **notifications:** document all services and event types ([af87cb0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/af87cb0935cc34da4b4c77a1e3eeec4854b438b5))
* **usage:** consolidate Docker, Windows, and source quick starts ([af87cb0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/af87cb0935cc34da4b4c77a1e3eeec4854b438b5))

## [3.8.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.7.5...3.8.0) (2026-07-24)


### Features

* **config:** add masterslate as the default support streamer ([79ec46c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79ec46c86118126c0ccaa5fa5fd69cf82b4c3845))
* **notifications:** add event selectors and test-notification controls ([79ec46c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79ec46c86118126c0ccaa5fa5fd69cf82b4c3845))
* notify when a newer release is available ([#43](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/43)) ([9cc00b1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9cc00b12cffb46f5d2d203636f5de0c917b3d26c))
* **web:** add config editor ([#40](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/40)) ([79ec46c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79ec46c86118126c0ccaa5fa5fd69cf82b4c3845))
* **web:** configure release update checks ([9cc00b1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9cc00b12cffb46f5d2d203636f5de0c917b3d26c))
* **web:** show dismissible update banner and version footer ([9cc00b1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9cc00b12cffb46f5d2d203636f5de0c917b3d26c))


### Bug Fixes

* **config:** migrate directly bind-mounted files ([#48](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/48)) ([f41bb47](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f41bb47f5d6c2eb4818d9d9039eeb996abebf74e))
* **config:** validate managed overrides and preserve notification settings ([79ec46c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79ec46c86118126c0ccaa5fa5fd69cf82b4c3845))
* **docs:** replace broken last commit badge ([#46](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/46)) ([78d3e43](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/78d3e433a1270e7ae51726eaa829daee39302f0b))
* **miner:** support live streamer removal and PubSub cleanup ([79ec46c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79ec46c86118126c0ccaa5fa5fd69cf82b4c3845))
* **notifications:** report detailed delivery failures and improve form layout ([79ec46c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79ec46c86118126c0ccaa5fa5fd69cf82b4c3845))
* **tests:** pin running version in update checks ([#49](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/49)) ([a08cc83](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a08cc83e1b020817e25be42a2a79d5ccad323f4b))
* **update:** handle startup-only intervals and send GitHub API headers ([9cc00b1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9cc00b12cffb46f5d2d203636f5de0c917b3d26c))
* **update:** validate release metadata and use the running package version ([9cc00b1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9cc00b12cffb46f5d2d203636f5de0c917b3d26c))
* **web:** improve dark-mode contrast and auto-dismiss status messages ([79ec46c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79ec46c86118126c0ccaa5fa5fd69cf82b4c3845))
* **web:** recognize math.inf as a startup-only interval ([9cc00b1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9cc00b12cffb46f5d2d203636f5de0c917b3d26c))
* **websocket:** synchronize topic updates and prevent duplicate subscriptions ([79ec46c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/79ec46c86118126c0ccaa5fa5fd69cf82b4c3845))

## [3.7.5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.7.4...3.7.5) (2026-07-23)


### Bug Fixes

* **docs:** replace broken GitHub badges ([#44](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/44)) ([52c0de5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/52c0de5a62a3383904b97917017aa09471607125))

## [3.7.4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.7.3...3.7.4) (2026-07-23)


### Bug Fixes

* **drops:** include game and campaign in daily progress entries ([bcad721](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bcad72188e5a2251e8020534efcb75d0d1ee8608))
* improve daily report activity details ([#41](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/41)) ([bcad721](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/bcad72188e5a2251e8020534efcb75d0d1ee8608))

## [3.7.3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.7.2...3.7.3) (2026-07-23)


### Documentation

* fix badges and document release notes ([#38](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/38)) ([46d2f7a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/46d2f7ae369867c81be11cb8223f5c40f5585374))
* **release:** document published release-note formatting ([46d2f7a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/46d2f7ae369867c81be11cb8223f5c40f5585374))

## [3.7.2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.7.1...3.7.2) (2026-07-23)


### Bug Fixes

* **auth:** remove unused Twitch passwords ([dd8feb6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dd8feb65d4f4311e32470c56cb449b60f291d86e))
* **config:** sanitize interrupted migration backups ([dd8feb6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dd8feb65d4f4311e32470c56cb449b60f291d86e))
* **docker:** seed config on fresh installs ([dd8feb6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dd8feb65d4f4311e32470c56cb449b60f291d86e))
* **docker:** seed config on fresh installs ([#36](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/36)) ([dd8feb6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dd8feb65d4f4311e32470c56cb449b60f291d86e))


### Documentation

* **config:** refine example logging defaults ([dd8feb6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dd8feb65d4f4311e32470c56cb449b60f291d86e))
* **docker:** clarify restart policy during first config seed ([dd8feb6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dd8feb65d4f4311e32470c56cb449b60f291d86e))

## [3.7.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.7.0...3.7.1) (2026-07-22)


### Bug Fixes

* format Discord alerts as code ([1840c7e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1840c7ed77ca6cf870a8c5cb17d3c42fedd6f55e))
* format Discord alerts as code ([#34](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/34)) ([1840c7e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1840c7ed77ca6cf870a8c5cb17d3c42fedd6f55e))

## [3.7.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.6.0...3.7.0) (2026-07-22)


### Features

* add SMTP alerts and persistent daily reports ([f3cdcbb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f3cdcbb0110936a641aee49188874b92182aa6d6))
* add SMTP alerts and persistent daily reports ([#32](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/32)) ([f3cdcbb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f3cdcbb0110936a641aee49188874b92182aa6d6))
* **reports:** persist daily report baselines across restarts ([f3cdcbb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f3cdcbb0110936a641aee49188874b92182aa6d6))


### Bug Fixes

* **config:** migrate existing configurations to SMTP and daily report settings ([f3cdcbb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f3cdcbb0110936a641aee49188874b92182aa6d6))


### Documentation

* document email alerts and daily report configuration ([f3cdcbb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f3cdcbb0110936a641aee49188874b92182aa6d6))

## [3.6.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.5.0...3.6.0) (2026-07-20)


### Features

* **release:** link Docker images from release notes ([be94b99](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/be94b99a4d4fb37f7a1b447d054f3ed5a07cd0b4))
* **release:** link Docker images from release notes ([#30](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/30)) ([be94b99](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/be94b99a4d4fb37f7a1b447d054f3ed5a07cd0b4))


### Documentation

* document multi-entry squash commits ([be94b99](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/be94b99a4d4fb37f7a1b447d054f3ed5a07cd0b4))
* expand historical changelog entries ([be94b99](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/be94b99a4d4fb37f7a1b447d054f3ed5a07cd0b4))

## [3.5.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.4.0...3.5.0) (2026-07-20)


### Features

* **config:** add schema-versioned configuration migrations ([#28](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/28)) ([064016d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/064016d561988a2981306a51fb61af38a3ff1bd9))
* **points:** add per-streamer channel points limits ([#28](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/28)) ([064016d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/064016d561988a2981306a51fb61af38a3ff1bd9))
* **priority:** add favorite streamer priority ([#28](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/28)) ([064016d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/064016d561988a2981306a51fb61af38a3ff1bd9))
* parallelize streamer startup ([#24](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/24)) ([ee947cd](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ee947cd999027b5f3da4e0cd116c0dd02108ca15))
* persist watch streak sessions ([#26](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/26)) ([9b43ec0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9b43ec01c4971123c338848aeb732434e988b7bf))


### Bug Fixes

* **drops:** refresh eligibility and skip collected fallback campaigns ([#28](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/28)) ([064016d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/064016d561988a2981306a51fb61af38a3ff1bd9))
* resolve fallback Twitch category names ([#27](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/27)) ([5f2b6d5](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5f2b6d54cd7b114940ad8682eb2e655f8cab669e))
* retry transient release please failures ([#29](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/29)) ([5fd85d4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5fd85d41682fe866b4cc46f23b3f600903e30e8d))


### Documentation

* document favorite priority, points limits, and migrated configuration ([#28](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/28)) ([064016d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/064016d561988a2981306a51fb61af38a3ff1bd9))

## [3.4.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.3.0...3.4.0) (2026-07-19)


### Features

* **drops:** report session progress during graceful shutdown ([#21](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/21)) ([02aa6d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/02aa6d647b07681991d56126aeb4e9ce5671ff03))


### Bug Fixes

* **analytics:** restore dashboards and bound log responses ([#21](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/21)) ([02aa6d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/02aa6d647b07681991d56126aeb4e9ce5671ff03))
* harden GQL request retries ([#23](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/23)) ([4fbced7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4fbced7164f3796a62ffd58bca4cbf28dbfaea95))


### Performance Improvements

* **analytics:** replace pandas chart filtering with lightweight processing ([#21](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/21)) ([02aa6d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/02aa6d647b07681991d56126aeb4e9ce5671ff03))


### Documentation

* **docker:** document reliable graceful shutdown settings ([#21](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/21)) ([02aa6d6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/02aa6d647b07681991d56126aeb4e9ce5671ff03))

## [3.3.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.2.0...3.3.0) (2026-07-18)


### Features

* **priority:** add followers to streamer source priority ([#18](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/18)) ([160678a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/160678a75313912b1e232d439cc7f99c3c6f51b0))


### Bug Fixes

* **config:** restore missing `StreamerSource` imports in migrated configurations ([#18](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/18)) ([160678a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/160678a75313912b1e232d439cc7f99c3c6f51b0))
* **discovery:** preserve configured and followed streamer source precedence ([#18](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/18)) ([160678a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/160678a75313912b1e232d439cc7f99c3c6f51b0))
* make streamer source priority default immutable ([619d76d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/619d76d87d75baa8372a72ebd23bc035148db55e))
* switch away from completed drop campaigns ([9dc4a6d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9dc4a6d2472d3a2fcd6d7fc99ca8cc90243443e6))
* switch away from completed drop campaigns ([#17](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/17)) ([7644156](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7644156144c47b8ed19a8725d6d90c6d2a81d6d4))


### Documentation

* document combined release workflow ([#13](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/13)) ([0fd98e2](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0fd98e2b680c15703411fe9e9c8d092f1d9eb0f9))
* document streamer source order and analytics configuration ([#18](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/18)) ([160678a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/160678a75313912b1e232d439cc7f99c3c6f51b0))
* update Docker Hub repository info ([#16](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/16)) ([d94c3f8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d94c3f87fb052487c3b1fad3fcbced4f301b4f8e))
* update project ownership and Docker Hub links ([#15](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/15)) ([ae31c29](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ae31c29b18a10c441a39b5605315cf06339fe12c))

## [3.2.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.1.1...3.2.0) (2026-07-17)


### Features

* **drops:** batch restricted-channel discovery ([#10](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/10)) ([5d06130](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5d0613025858a88b544635fcbfbe2b59b9334587))
* **drops:** load campaign and badge catalogs from shared gists ([#10](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/10)) ([5d06130](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5d0613025858a88b544635fcbfbe2b59b9334587))
* **drops:** support cross-category Special Events campaigns ([#10](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/10)) ([5d06130](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5d0613025858a88b544635fcbfbe2b59b9334587))


### Performance Improvements

* **drops:** cache gist data and batch catalog persistence ([#10](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/10)) ([5d06130](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5d0613025858a88b544635fcbfbe2b59b9334587))


### Documentation

* **termux:** mark legacy setup instructions as outdated ([#11](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/11)) ([e57bff9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e57bff9f0e5acfd05f5fcce3ffd8109a3a69f468))
* **windows:** expand executable setup and troubleshooting ([#11](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/11)) ([e57bff9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e57bff9f0e5acfd05f5fcce3ffd8109a3a69f468))


### Continuous Integration

* avoid duplicate feature-branch test runs ([#11](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/11)) ([e57bff9](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e57bff9f0e5acfd05f5fcce3ffd8109a3a69f468))

## [3.1.1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/3.1.0...3.1.1) (2026-07-17)


### Bug Fixes

* use bare release tags on master ([#8](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/8)) ([415591c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/415591c37e1e87e15e63d3faeacb70b8ff5af163))

## [3.1.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/Twitch-Channel-Points-Miner-v2-3.0.0...Twitch-Channel-Points-Miner-v2-3.1.0) (2026-07-16)


### Features

* discover and schedule upcoming Twitch drops ([f0f0a4d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f0f0a4dd6afd5d989f949403d55d75d94a1a472a))


### Bug Fixes

* allow Release Please to calculate future versions ([a9b2489](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a9b24896903ef4bed2319f43da397f57d471442e))
* discover channel-advertised drop campaigns ([77e6382](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/77e63820ae91dd1b773bb6c17d8eacdefb60f0ee))
* skip category discovery when drops inventory is unavailable ([54410df](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/54410dfb28c1cbbd252534fdba2b37c6759c46a7))

## [3.0.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/Twitch-Channel-Points-Miner-v2-3.0.0...Twitch-Channel-Points-Miner-v2-3.0.0) (2026-07-16)


### Bug Fixes

* discover channel-advertised drop campaigns ([77e6382](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/77e63820ae91dd1b773bb6c17d8eacdefb60f0ee))

## [3.0.0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/compare/Twitch-Channel-Points-Miner-v2-2.0.5...Twitch-Channel-Points-Miner-v2-3.0.0) (2026-07-15)


### Features

* add category-based Twitch Drops mining ([222f91a](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/222f91a03136a17024da4a2073a99de5d000f08e))
* add configurable date format for logs and analytics ([a310678](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a310678f6263e797e6b65d3efba90553513d2a4a)), closes [#818](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/818)
* add persistent Docker configuration with live reload ([0c40ee7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0c40ee7f2b21061046574f4dc202eef428e123d1))
* add Python 3.14 support ([7619e1c](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7619e1c4d9fd2b556baf3b2378ea90e62914659f))
* add typed GQL integration layer ([6cd56bb](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6cd56bb407fdf2a03688ba230dd8274562e65cf8))
* add typed GQL integration with branch compatibility ([552771f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/552771f7cca7c86c7d40959b098e73d18acb624b))
* add Windows executable packaging ([8e09e37](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8e09e37ab830d7eb567aa4acd2800fb42bd3a2a6))
* add Windows releases and improve Drops campaign detection ([42c9757](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/42c97578fc221f7c9b85be95c21a83f00902ddef))
* **analytics:** add bulk streamer data deletion ([815dddc](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/815dddcc2405caf77d275630e741bac62cd7aa3c))
* **analytics:** improve log polling and dashboard refresh ([a6fe140](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a6fe140c32c2c31e609420caf525a4c11ad83e75))
* configure concurrent streams watched ([#787](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/787)) ([45ac808](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/45ac80808bc5291041588394115824c56ae6b810))


### Bug Fixes

* add Windows release asset packaging to Release Please ([80f2417](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/80f2417aada7f1b208c867aaba3762ccded4fa2c))
* address drop parser review feedback ([d92f832](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d92f832e66f6bdc5b0de07893096d28dfc6049c7))
* address typed GQL review feedback ([5d490fa](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5d490fab2497fe92aca6b00b68a41527100b1077))
* associate unlabeled watch drops with single campaigns ([121e329](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/121e3298eb16a15fcaaf690c24d35614490d601d))
* associate unlabeled watch drops with single campaigns ([da7ae56](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/da7ae56b70ebcbca8c08ba2646701426f0f7e865))
* avoid Actions Secrets API in badge workflows ([8c81aed](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/8c81aed3213d6df2b746b2fce8730637c2533ac0))
* clear stale drop eligibility during category refresh ([6f2af06](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/6f2af0609df11e05db48459d4a62bc27a1ed664b))
* **config:** report missing imports clearly ([26a1579](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/26a1579b8e14d830a1691b148183423a5e4b9f4f))
* **dashboard:** improve drop cards and theme restoration ([5465066](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/546506687e08e05852a1d5ea1b185c4c1766d550))
* detect all earned badges in drop campaigns ([d72c704](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d72c7042f717dbbb3fd38fa2b3105b19ff4ea6c3))
* discover new drops in completed campaigns ([dca34ba](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/dca34ba74d33195e8e857ad77275898ec24cbd0c))
* exclude completed campaigns from drop category discovery ([efe5aa4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/efe5aa45e1b8cafde31b382e3bb9b6b79f4da468))
* exclude subscriber-only rewards from watch drop campaigns ([e92acf4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e92acf40ac1424e12e517fc51988e9bf04159f2c))
* extend watch streak tracking window ([0f6e2b7](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/0f6e2b7fa803dc1c687b08a230ce17074dcbe5df))
* **followers:** restore follower loading support ([ce8043f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/ce8043f9fa72ca26cd0d8ce4c9caeaf7cbc406b1))
* forward CLI arguments from Windows launcher ([12879ec](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/12879ecc4c8c522221a4e52cfcf7e08199ddde4b))
* grant badge workflows permission to push ([5de0275](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5de0275abbe067a6106e3df2bae251171dae6778))
* handle unavailable stream info gracefully ([b8818a3](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b8818a39f18a6105ff851dbc9fe3267ed4d0bc01))
* harden typed GQL response handling ([7e25de4](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/7e25de47edc532bbb6d8e78d57d6516fc6e2e202))
* only report newer GitHub versions ([5754a01](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5754a01266bd6ff5b37560c5caf02ceabcf9ed9f))
* preserve branch features across typed GQL integration ([eba01df](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/eba01df8ad822bc54826de12e52dc8fde49a19e2))
* preserve drop eligibility during category refresh ([f41bfb6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/f41bfb692eea6638f5b530171425581e3e10d063))
* preserve transient channel ID lookup failures ([e18b1f6](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/e18b1f695a8a563efb1c77add25e72d37f2ebed3))
* prevent concurrent badge workflow push conflicts ([a9a28a0](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a9a28a02b30e30b9f9d15dc649802767504d1b0a))
* recover from invalid Twitch auth and partial point data ([3c45414](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/3c45414b17fdf61861464fe4a8b307d03e38adef))
* refresh badge inventory and pin PyInstaller ([a9fc1b1](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/a9fc1b197f0cf3edcf0c29e1cf99f51233629587))
* remove obsolete m3u8 stream playback simulation ([#791](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/issues/791)) ([5733820](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5733820905577555a1a7a9275dc2463096c47389))
* replace stale Twitch GraphQL operations ([924838e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/924838e6dc5e8a394ef18e2c57000bfedf582c57))
* retry badge checks and use Python 3 cookie viewer ([feb4714](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/feb4714c8bdd15adb01a0e73f12e3387c1d3764d))
* **security:** harden analytics and remove obsolete dependencies ([8041681](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/80416811bc37447cd19d6ee35f91bb5fb819c027))
* **security:** harden authentication and session storage ([d36b2ee](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/d36b2ee7bcc04964a3f4d4ae4f8071c525eb3b70))
* **security:** harden external requests and analytics logs ([b02cc85](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b02cc85636eb237e2fcad80a65af9a724b8857bc))
* stop watching completed drop campaigns immediately ([b46a0be](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/b46a0be77e174b8ae191402beaaf40b56f073abd))
* target dispatched branch in release workflow ([cf9e114](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/cf9e11476b695df466cd5cedd449bedd17a92067))
* throttle watch events and update persisted query hash ([995d254](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/995d2544118d07cbc795acffb26d03cb3c26e575))
* use category campaign eligibility for drop selection ([381568e](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/381568e8d4b2ee897bccfb9123ee824c2f14c848))


### Documentation

* add build and testing contribution guides ([9904e4b](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/9904e4b110f6e5c31604e586eebf4b9977bcade7))
* clarify configuration reload limitations ([5cc363f](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/5cc363fba3d2dcb27677cc936bb459df0a58e664))
* document Docker TZ environment setting ([4c047fc](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/4c047fcc019d6f4e5a15e917c4fb152955028094))
* overhaul README for config-based workflow ([1b2742d](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/1b2742d4706d4098e536d567331735e446a2918c))
* update category input and Python guidance ([2f8bb83](https://github.com/zarmstrong/Twitch-Channel-Points-Miner-v3/commit/2f8bb83e6e3b127a03dcbe96e0bc71dc49f53b1e))
