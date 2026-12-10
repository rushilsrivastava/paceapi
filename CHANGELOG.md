# Changelog

## [0.7.1](https://github.com/rushilsrivastava/paceapi/compare/v0.7.0...v0.7.1) (2026-12-10)


### Bug Fixes

* log a handled store failure as a warning ([#135](https://github.com/rushilsrivastava/paceapi/issues/135)) ([c8a0a4a](https://github.com/rushilsrivastava/paceapi/commit/c8a0a4a6560bf1cf4e0bee36889c5603d1633a389485b1eea08f24622e43de94))

## [0.7.0](https://github.com/rushilsrivastava/paceapi/compare/v0.6.0...v0.7.0) (2026-12-09)


### ⚠ BREAKING CHANGES

* key a route on the fields of its query parameter model ([#132](https://github.com/rushilsrivastava/paceapi/issues/132))

### Features

* key a route on the fields of its query parameter model ([#132](https://github.com/rushilsrivastava/paceapi/issues/132)) ([daa9360](https://github.com/rushilsrivastava/paceapi/commit/daa9360617407bcac7a8d3ae594c6c9af4e1723b0fd8f312444ef55c53905e7f))

## [0.6.0](https://github.com/rushilsrivastava/paceapi/compare/v0.5.0...v0.6.0) (2026-12-09)


### ⚠ BREAKING CHANGES

* key a route on its declared query parameters even if it takes the request ([#128](https://github.com/rushilsrivastava/paceapi/issues/128))

### Features

* key a route on its declared query parameters even if it takes the request ([#128](https://github.com/rushilsrivastava/paceapi/issues/128)) ([ff772f4](https://github.com/rushilsrivastava/paceapi/commit/ff772f4c7a5a52346fcb8fd6a0223be03a2bc55283b64364eb19da54aa7405c5))


### Bug Fixes

* know a security scheme through what wraps it ([#130](https://github.com/rushilsrivastava/paceapi/issues/130)) ([ae428fc](https://github.com/rushilsrivastava/paceapi/commit/ae428fc38a1b6f5ff110706bd5526bcb9f669b9d8b15c56b10d3ddf141cda5c0))

## [0.5.0](https://github.com/rushilsrivastava/paceapi/compare/v0.4.0...v0.5.0) (2026-12-08)


### ⚠ BREAKING CHANGES

* cache a FastAPI route by the query parameters it declares ([#125](https://github.com/rushilsrivastava/paceapi/issues/125))

### Features

* cache a FastAPI route by the query parameters it declares ([#125](https://github.com/rushilsrivastava/paceapi/issues/125)) ([e2f6fcd](https://github.com/rushilsrivastava/paceapi/commit/e2f6fcddbf805474c661048de5474d99fe01c7154f256ac6f3a9d4c2dcf3511f))
* remove the values other releases cached ([#120](https://github.com/rushilsrivastava/paceapi/issues/120)) ([3efc844](https://github.com/rushilsrivastava/paceapi/commit/3efc8441b59c5b48850f31655144b55200bf540b4be63daeb74f03bbcf2f683c))


### Bug Fixes

* keep cached responses apart for routes under different hosts ([#119](https://github.com/rushilsrivastava/paceapi/issues/119)) ([8c4c234](https://github.com/rushilsrivastava/paceapi/commit/8c4c2347af06bd3384783ca3a16981f5733575f97a14eae8a8fcf34c96e9d03c))

## [0.4.0](https://github.com/rushilsrivastava/paceapi/compare/v0.3.0...v0.4.0) (2026-12-08)


### ⚠ BREAKING CHANGES

* send max-age with cached responses by default ([#116](https://github.com/rushilsrivastava/paceapi/issues/116))

### Features

* cache a route under its endpoint's name by default ([#108](https://github.com/rushilsrivastava/paceapi/issues/108)) ([c776500](https://github.com/rushilsrivastava/paceapi/commit/c776500d5e259bcc2ae4d4d90b948ba75f28a61207019deed2bb3dcd0deb138e))
* send max-age with cached responses by default ([#116](https://github.com/rushilsrivastava/paceapi/issues/116)) ([7597db6](https://github.com/rushilsrivastava/paceapi/commit/7597db6653ef82ba9eb589777b8cb2ca384f22205e1124ad6880145b62281d82))
* set a limiter's or cache's clock after it is created ([#109](https://github.com/rushilsrivastava/paceapi/issues/109)) ([3c92dfd](https://github.com/rushilsrivastava/paceapi/commit/3c92dfd6dbf91be959470d14a92794b277d8c9e8072d791029f324e3ec53370b))


### Documentation

* put the previous store back at shutdown in the startup example ([#111](https://github.com/rushilsrivastava/paceapi/issues/111)) ([ffef162](https://github.com/rushilsrivastava/paceapi/commit/ffef162f2ee2fa6bfbe41fade30069b7d8f15017470ad28123d0fd1895746999))

## [0.3.0](https://github.com/rushilsrivastava/paceapi/compare/v0.2.1...v0.3.0) (2026-12-08)


### Features

* set a cache's or limiter's store after it is created ([#97](https://github.com/rushilsrivastava/paceapi/issues/97)) ([dec7f57](https://github.com/rushilsrivastava/paceapi/commit/dec7f57b6408dd4f334560f21b79b80802d2f7080cd0d3031e648a6102a630a8))


### Bug Fixes

* read a key object's annotations where its __call__ was written ([#93](https://github.com/rushilsrivastava/paceapi/issues/93)) ([8341edc](https://github.com/rushilsrivastava/paceapi/commit/8341edcf15b80b0ee3b529262a12ffec40a6cb27698975a83eb4d531d761b7cc))
* stop a shared load when the caller that began it is cancelled ([#96](https://github.com/rushilsrivastava/paceapi/issues/96)) ([6e86a83](https://github.com/rushilsrivastava/paceapi/commit/6e86a83a22e3c42a89009a42937705b7ab96404e1f4a2a7387c1e694be77bd3a))

## [0.2.1](https://github.com/rushilsrivastava/paceapi/compare/v0.2.0...v0.2.1) (2026-12-07)


### Bug Fixes

* refuse a key whose annotations hide a FastAPI dependency ([#86](https://github.com/rushilsrivastava/paceapi/issues/86)) ([d692aff](https://github.com/rushilsrivastava/paceapi/commit/d692aff3fde1755f731cd3da15176d9b982d5da0e3a90403861b08688ae768c2))

## [0.2.0](https://github.com/rushilsrivastava/paceapi/compare/v0.1.0...v0.2.0) (2026-12-07)


### Features

* cache responses per user with Cache(caller=) ([#78](https://github.com/rushilsrivastava/paceapi/issues/78)) ([466d6ec](https://github.com/rushilsrivastava/paceapi/commit/466d6ec1b2e8b71be7b2f62625cec5d8dfdbc87d394480c14d8e3d6d6bb93d67))


### Bug Fixes

* skip the cache for a blank entity instead of raising ([#70](https://github.com/rushilsrivastava/paceapi/issues/70)) ([886ab26](https://github.com/rushilsrivastava/paceapi/commit/886ab26f136fd32eed664a9e44a61ddbad509dedaa5a65f3f375a89bc90c9e27))

## [0.1.0](https://github.com/rushilsrivastava/paceapi/compare/v0.0.1...v0.1.0) (2026-12-05)


### ⚠ BREAKING CHANGES

* `Namespace.response(type=)` is removed, and `CacheErrorEvent` has a new required field, `source`, before `error`.
* `Cache()` no longer caches a response for a request that carries `Authorization` or `Cookie` on a route that is not `shared=True`. Pass `credentials=["Authorization", "Cookie"]` for the previous behavior.
* rename the public API and cache responses per caller ([#37](https://github.com/rushilsrivastava/paceapi/issues/37))

### Features

* add a meter and failures-only limits ([#12](https://github.com/rushilsrivastava/paceapi/issues/12)) ([3d298ab](https://github.com/rushilsrivastava/paceapi/commit/3d298ab62cefbe5616c4f38c4ca2994e10edecee89570493d9e5a67f94dc61b5))
* add a Redis store ([#9](https://github.com/rushilsrivastava/paceapi/issues/9)) ([c58231d](https://github.com/rushilsrivastava/paceapi/commit/c58231d39451974da50ce75b36ad2bb22150687c71ec3ca8916da78751c916b8))
* add an OpenTelemetry observer ([#14](https://github.com/rushilsrivastava/paceapi/issues/14)) ([ac4771b](https://github.com/rushilsrivastava/paceapi/commit/ac4771b74459e8696da51484da9170436adaa991ddf681cdd2d632e77612f712))
* add FastAPI rate limiting with keys, headers and a guide ([#4](https://github.com/rushilsrivastava/paceapi/issues/4)) ([f0be57b](https://github.com/rushilsrivastava/paceapi/commit/f0be57b5a1b87ded032f838ba7024d589151a3b07d6b21f889f1027e6fc18b07))
* add MongoDB and Memcached stores ([#50](https://github.com/rushilsrivastava/paceapi/issues/50)) ([58e50ca](https://github.com/rushilsrivastava/paceapi/commit/58e50ca0b2ba68c09533e613e87cf113f91e63da33b0b9968a061f956933994c))
* add the cache core ([#18](https://github.com/rushilsrivastava/paceapi/issues/18)) ([4e14aaf](https://github.com/rushilsrivastava/paceapi/commit/4e14aaf2f546190b4369abfdd4a8bc8b3c09825b4e07ebb8714c29e836b69812))
* add the rate limiter core ([#2](https://github.com/rushilsrivastava/paceapi/issues/2)) ([98d4ac6](https://github.com/rushilsrivastava/paceapi/commit/98d4ac67573705f6d46ba6accd32d203e1e1ab391e4dc25480ea05c7deee51a9))
* add the Starlette middleware and decorator ([#11](https://github.com/rushilsrivastava/paceapi/issues/11)) ([a9e501d](https://github.com/rushilsrivastava/paceapi/commit/a9e501d52568f876179bf3c9a179d5fb10140cf5249ee9fe28932dc815d863fd))
* answer identical requests with one call ([#32](https://github.com/rushilsrivastava/paceapi/issues/32)) ([e2732a1](https://github.com/rushilsrivastava/paceapi/commit/e2732a192f9e10e257842a04b0476e2b413e42bec1dd18219e9393cf0733a88f))
* cache async functions with a decorator ([#20](https://github.com/rushilsrivastava/paceapi/issues/20)) ([3eefcb8](https://github.com/rushilsrivastava/paceapi/commit/3eefcb844a9c1ff8332b868dd6bea45e4cfb5efa748ea9c5a0467bffb48b7cd8))
* cache the response FastAPI sends ([#44](https://github.com/rushilsrivastava/paceapi/issues/44)) ([64c647a](https://github.com/rushilsrivastava/paceapi/commit/64c647a837f7fab1df28fdacef4be9a762e28826e57c951229b1effce3d937b6))
* give a request only so long to answer ([#30](https://github.com/rushilsrivastava/paceapi/issues/30)) ([614aa73](https://github.com/rushilsrivastava/paceapi/commit/614aa7377add52127d2e4b1a1f01057040a137361dbe0cd8b004347509092b27))
* give cached values back as their declared type ([#19](https://github.com/rushilsrivastava/paceapi/issues/19)) ([9706abf](https://github.com/rushilsrivastava/paceapi/commit/9706abfa3ef685a3a43a55e1849b0e2608bf7f072a6cdb56e30d446ee49c72ba))
* handle a slow or failing store ([#10](https://github.com/rushilsrivastava/paceapi/issues/10)) ([3d8574e](https://github.com/rushilsrivastava/paceapi/commit/3d8574eb5d205d1dd58ab1aec8b6c2c4993020b4b2f7bd63cb76e354802a744c))
* keep a cache in Redis ([#21](https://github.com/rushilsrivastava/paceapi/issues/21)) ([97cdb0a](https://github.com/rushilsrivastava/paceapi/commit/97cdb0ae96395f88258f8a4c0b51137d8351202b884040bba9575b0f865c7182))
* keep a copy of what a cache reads in memory ([#27](https://github.com/rushilsrivastava/paceapi/issues/27)) ([6f6969e](https://github.com/rushilsrivastava/paceapi/commit/6f6969e6bec86eef962ba5a6e53bcdbe95e3986130aebf4d002ac4e9a7d9775e))
* keep a route's response ([#23](https://github.com/rushilsrivastava/paceapi/issues/23)) ([73c9cb1](https://github.com/rushilsrivastava/paceapi/commit/73c9cb12da27ccb0a46f328121d22665518e45ce1e9973ba27d9ea68d20aa81a))
* keep responses in front of an app ([#26](https://github.com/rushilsrivastava/paceapi/issues/26)) ([619f944](https://github.com/rushilsrivastava/paceapi/commit/619f94442782c3a3c671fcabce37e90084756ae9d743694b17fe272a5379df99))
* limit how many requests are in flight at once ([#29](https://github.com/rushilsrivastava/paceapi/issues/29)) ([3cddc47](https://github.com/rushilsrivastava/paceapi/commit/3cddc47284675a51d5609a352263b26ef4114784bc1fac7d2e3af19df3dec16a))
* make a cached value once across processes ([#22](https://github.com/rushilsrivastava/paceapi/issues/22)) ([5e97578](https://github.com/rushilsrivastava/paceapi/commit/5e9757829617f62b1b3787cb4f963fbf13bb28b29d69eed732cef02f4662313d))
* make per-caller response caching opt-in ([#41](https://github.com/rushilsrivastava/paceapi/issues/41)) ([c5766a6](https://github.com/rushilsrivastava/paceapi/commit/c5766a633a945170628893b4a3449874ba826bd79ce937ab7d6f3b26358fbda6))
* pre-release hardening and docs rewrite ([#36](https://github.com/rushilsrivastava/paceapi/issues/36)) ([06b5c81](https://github.com/rushilsrivastava/paceapi/commit/06b5c811038aa90527f1a651329a9097d0a25818b0285b16e823553952de2b1f))
* rename the public API and cache responses per caller ([#37](https://github.com/rushilsrivastava/paceapi/issues/37)) ([cdf1d54](https://github.com/rushilsrivastava/paceapi/commit/cdf1d54bdea6a7d56fb0d434cefd597d8224b5c943906196cd6de034ba9c0d8d))
* show the 429 in OpenAPI and add the IETF headers ([#13](https://github.com/rushilsrivastava/paceapi/issues/13)) ([0b0cf7c](https://github.com/rushilsrivastava/paceapi/commit/0b0cf7c6b0df8579041daf45355406a403ed7db041b3702e1d2d15dcb2313b78))
* support Unix socket proxies and improve key and scope names ([#7](https://github.com/rushilsrivastava/paceapi/issues/7)) ([2a085c6](https://github.com/rushilsrivastava/paceapi/commit/2a085c6e6035ec18837134009a5e78339503568d45ee275f5aa5a78873f72e78))
* turn a cache off ([#24](https://github.com/rushilsrivastava/paceapi/issues/24)) ([0951190](https://github.com/rushilsrivastava/paceapi/commit/09511903363b7fca823de9cd6cfe18b708ea3d04495ed3f5aec1b1c4f66f2bca))
* turn away what matters least under load ([#31](https://github.com/rushilsrivastava/paceapi/issues/31)) ([c9d296d](https://github.com/rushilsrivastava/paceapi/commit/c9d296d8bc54140b893ab3b319a28160e021e6181b54f10b1dc58f69fe3d6b38))


### Bug Fixes

* back off longer when MongoDB or Memcached workers race for a key ([#57](https://github.com/rushilsrivastava/paceapi/issues/57)) ([1f99dcb](https://github.com/rushilsrivastava/paceapi/commit/1f99dcb1f413226755608d37a52c6d2707620e1f16be920de848d4a5369631c7))
* cache a Starlette user's responses per scope ([#42](https://github.com/rushilsrivastava/paceapi/issues/42)) ([3931115](https://github.com/rushilsrivastava/paceapi/commit/393111507a0d55e5a4e96d3519c6e94262719a4d6a31cff96736668650f77d24))
* check TTL indexes when MongoStore creates none ([#56](https://github.com/rushilsrivastava/paceapi/issues/56)) ([15be141](https://github.com/rushilsrivastava/paceapi/commit/15be1415872cb06c2550f3f91524318521bf88d805bab545012157e389643f47))
* keep a change dropped while a cache settles ([#25](https://github.com/rushilsrivastava/paceapi/issues/25)) ([4abbb37](https://github.com/rushilsrivastava/paceapi/commit/4abbb37a8acf683350e4a94d51945787f66410d7168e4b41e3ca1278b3bebcc4))
* purge invalidates instead of raising on a store without sweep ([#60](https://github.com/rushilsrivastava/paceapi/issues/60)) ([99120c8](https://github.com/rushilsrivastava/paceapi/commit/99120c8924bf79bc097a29ddb843dccb3fda93f96a63101fa65e423112b9b255))
* refuse a client from another library when a store is made ([#59](https://github.com/rushilsrivastava/paceapi/issues/59)) ([7d368d1](https://github.com/rushilsrivastava/paceapi/commit/7d368d1f501b7fee7ed6ca1c4a002caa80459c568b83a67d1eec27cd2b2e56b4))
* report the serializer as the source when a refresh joins a load ([#45](https://github.com/rushilsrivastava/paceapi/issues/45)) ([67043ae](https://github.com/rushilsrivastava/paceapi/commit/67043ae817256585df54a612d081178182d449798024aa31dec340d33df31623))
* stop coalescing requests from different Starlette users ([#47](https://github.com/rushilsrivastava/paceapi/issues/47)) ([12b8e11](https://github.com/rushilsrivastava/paceapi/commit/12b8e11f88c7dccb45d9b480281619f541a38a0ae751ba63e345eac77ac6d706))
* support ty 1.0 type checking and gate CI on it ([#53](https://github.com/rushilsrivastava/paceapi/issues/53)) ([7cff958](https://github.com/rushilsrivastava/paceapi/commit/7cff958285b2d1155fc83613b8755e34b02da9c5425a6d4f44562bad859e52c9))
* treat a FastAPI security scheme's header as a credential ([#48](https://github.com/rushilsrivastava/paceapi/issues/48)) ([1d4f048](https://github.com/rushilsrivastava/paceapi/commit/1d4f048b68c53a37549e593e8694f267dfa208159c8ff5974530ac34b820859c))


### Documentation

* add design principles to AGENTS.md ([#40](https://github.com/rushilsrivastava/paceapi/issues/40)) ([2857506](https://github.com/rushilsrivastava/paceapi/commit/2857506ac0e8d5301eb637300e1e6914244eaf59007f4561b6e0a4dc81d49461))
* add migration guide for limits ([#51](https://github.com/rushilsrivastava/paceapi/issues/51)) ([4094586](https://github.com/rushilsrivastava/paceapi/commit/4094586b1ac9547b970fbf6f1e8397b3e9a27a9d86cdaaaa65c39366ce95851c))
* add recipes and the slowapi migration guide ([#15](https://github.com/rushilsrivastava/paceapi/issues/15)) ([b272d66](https://github.com/rushilsrivastava/paceapi/commit/b272d66dc1c1b1d01b3d687fb48225577fa8e80c4cc7df3dd1b34ccc334b42c6))
* add tested examples for 51 options ([#39](https://github.com/rushilsrivastava/paceapi/issues/39)) ([6aa2f13](https://github.com/rushilsrivastava/paceapi/commit/6aa2f13e58d129e3539860d64963c4703e4ccb9de2a4ac438c9f6beb0a2f83dd))
* correct the security scheme wording in the cache docstrings ([#49](https://github.com/rushilsrivastava/paceapi/issues/49)) ([a9c81ff](https://github.com/rushilsrivastava/paceapi/commit/a9c81ff5e097c879b426567a8477436486cdc851f63b29a2f0cd359c1c7c2fa3))
* explain fixed window starts and concurrent cache misses ([#43](https://github.com/rushilsrivastava/paceapi/issues/43)) ([c5b99ca](https://github.com/rushilsrivastava/paceapi/commit/c5b99ca068bf3207b695c0e11babc6f07b2473ab74c04d63af46df0559eff9e8))
* explain what a request costs, and when that is known ([#17](https://github.com/rushilsrivastava/paceapi/issues/17)) ([eb91fa5](https://github.com/rushilsrivastava/paceapi/commit/eb91fa5a5437356b0f68e03b210cf1a13264322840e6bcdd93bd8d150809e8bb))
* name the MongoDB and Memcached stores as built in ([#54](https://github.com/rushilsrivastava/paceapi/issues/54)) ([b36ac87](https://github.com/rushilsrivastava/paceapi/commit/b36ac8705fe1e5a4e87fee4dd80906f422e5e6e0f55a6efef29e6b5873000da3))
* rewrite public docstrings ([#38](https://github.com/rushilsrivastava/paceapi/issues/38)) ([8fc4244](https://github.com/rushilsrivastava/paceapi/commit/8fc42443de63254483f505474ab08cec3f337d8e8bf8f9ebb6775bacc1fa2ade))
* size the emcache pool in the Memcached example ([#58](https://github.com/rushilsrivastava/paceapi/issues/58)) ([3ace753](https://github.com/rushilsrivastava/paceapi/commit/3ace75393aba75fe0e0670708740753b881cfa7ef3d642982310d4d5c853def5))
* teach the cache and moving from fastapi-cache2 ([#28](https://github.com/rushilsrivastava/paceapi/issues/28)) ([f69009b](https://github.com/rushilsrivastava/paceapi/commit/f69009b6d2d8bb75e55c7a21a8784147b8d768732929b3a28e8dcaad385a0317))
* teach traffic management ([#33](https://github.com/rushilsrivastava/paceapi/issues/33)) ([948ed77](https://github.com/rushilsrivastava/paceapi/commit/948ed77feb86c1636b9256021453354bb725f313cb6165088a79b25c6cfcef66))
* update install instructions for the first release ([#46](https://github.com/rushilsrivastava/paceapi/issues/46)) ([219fde3](https://github.com/rushilsrivastava/paceapi/commit/219fde3ccb96b7dc4d328c1e8ff108935786142b6b9e27ae4b179f04766e6ce5))

## 0.0.1 (2026-12-01)


### Documentation

* say that 0.0.1 only reserves the name ([2894715](https://github.com/rushilsrivastava/paceapi/commit/289471566400b93fd792f4856b1160b12036899e7c4e2c653a902f63fb5a2c1a))
