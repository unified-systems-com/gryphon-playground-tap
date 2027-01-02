# Changelog

## [0.8.1](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.8.0...v0.8.1) (2027-01-02)


### Bug Fixes

* require tap 0.10.0 ([1c3776e](https://github.com/unified-systems-com/gryphon-playground-tap/commit/1c3776efa027be8e7a8d387d3a87371eb48da943))
* require tap 0.10.0 ([054647b](https://github.com/unified-systems-com/gryphon-playground-tap/commit/054647b3db81730f297120aa5efb142b2d2268ac))

## [0.8.0](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.7.5...v0.8.0) (2026-12-31)


### ⚠ BREAKING CHANGES

* requires tap >=0.10.0-rc.1 and grid_fixtures >=0.5.0.

### Bug Fixes

* run on tap 0.10 ([d6df2c9](https://github.com/unified-systems-com/gryphon-playground-tap/commit/d6df2c999afd83f1aad0cf73194c10a81d9dd83a))
* the playground and soak records name grid_fixtures by commit beside its tag ([c917fa5](https://github.com/unified-systems-com/gryphon-playground-tap/commit/c917fa5c432807340af17c20112e16088478008b))

## [0.7.5](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.7.4...v0.7.5) (2026-12-29)


### Bug Fixes

* **gridkin:** regenerate the envelope oracles for per-key flip_map ([04f21c7](https://github.com/unified-systems-com/gryphon-playground-tap/commit/04f21c72c28466b3f7957b4b5c2a25066e8fe1b5))
* **gridkin:** regenerate the envelope oracles for per-key flip_map ([3bdae89](https://github.com/unified-systems-com/gryphon-playground-tap/commit/3bdae896e4da4e7788b15d6d348ac2803aa48d3b))

## [0.7.4](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.7.3...v0.7.4) (2026-12-08)


### Bug Fixes

* raise the tap floor to v0.7.1 and grid_fixtures to v0.4.3 (tap[#1760](https://github.com/unified-systems-com/gryphon-playground-tap/issues/1760)) ([7003f67](https://github.com/unified-systems-com/gryphon-playground-tap/commit/7003f67f5533c63d0d7e2219baeba3fcc7b39cf1))
* raise the tap floor to v0.7.1 and grid_fixtures to v0.4.3 (tap[#1760](https://github.com/unified-systems-com/gryphon-playground-tap/issues/1760)) ([3422c16](https://github.com/unified-systems-com/gryphon-playground-tap/commit/3422c1602c4bdea9b790dabc998fc68e5c6ff961))

## [0.7.3](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.7.2...v0.7.3) (2026-12-04)


### Features

* **gridkin:** judge the RETURN refusals instead of skipping them ([cf9ba5b](https://github.com/unified-systems-com/gryphon-playground-tap/commit/cf9ba5b3e7828071466a6cbd257e560af8c42133))
* **gridkin:** judge the RETURN refusals instead of skipping them ([cc0ac62](https://github.com/unified-systems-com/gryphon-playground-tap/commit/cc0ac6255454571ef2ea03eaa89f1789b4dc6217))


### Bug Fixes

* **ci:** pin the fuzz campaign and nightly to tap main 4c715006 ([5ee638f](https://github.com/unified-systems-com/gryphon-playground-tap/commit/5ee638f7729ecfa6cdaec0e56ddc64acf60bf347))
* **ci:** pin the fuzz campaign and nightly to tap main 4c715006 ([9932d64](https://github.com/unified-systems-com/gryphon-playground-tap/commit/9932d64bdb4eaca7d47ad18f71714a16e360a031))
* **gridkin:** address Codacy on the refusal lanes ([303c11f](https://github.com/unified-systems-com/gryphon-playground-tap/commit/303c11f4868d07e9729e2bcaf51501db6dc38b77))

## [0.7.2](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.7.1...v0.7.2) (2026-12-03)


### Bug Fixes

* **gridkin:** track Gryphon's always-present rows and duplicate-key refusal ([542f0a0](https://github.com/unified-systems-com/gryphon-playground-tap/commit/542f0a0d46750df55982a8a325a87eed1d4e1a9e))
* **gridkin:** track Gryphon's always-present rows and duplicate-key refusal ([ebef570](https://github.com/unified-systems-com/gryphon-playground-tap/commit/ebef570b23b2fa79369d3c3a0e309eba590ae5b6))

## [0.7.1](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.7.0...v0.7.1) (2026-12-02)


### Bug Fixes

* **ci:** pin plugin-ci to tap main 4c715006, which pulls the db image ([54ae5b5](https://github.com/unified-systems-com/gryphon-playground-tap/commit/54ae5b55ab2d8ec7547d98c49c1291efcbf322fa))
* **gridkin:** the SQL comparison unquotes Django's generated table aliases ([3897b50](https://github.com/unified-systems-com/gryphon-playground-tap/commit/3897b50b06ccee54d96793458fc8369863fee736))
* **gridkin:** the SQL comparison unquotes Django's generated table aliases ([384f8b3](https://github.com/unified-systems-com/gryphon-playground-tap/commit/384f8b3c51b75043ddddf9558bc9691913b644f2))
* **gridkin:** unquote an alias declaration only after FROM/JOIN "&lt;table&gt;" ([0359d95](https://github.com/unified-systems-com/gryphon-playground-tap/commit/0359d9596864f1ac41e7d4087e687ae890c0be5e))
* **gridkin:** unquote Django aliases only in alias positions ([067cf71](https://github.com/unified-systems-com/gryphon-playground-tap/commit/067cf71103c1b771b23e19eba11ef80bbad910db))
* **gridkin:** unquote only the aliases a statement declares ([8e05f99](https://github.com/unified-systems-com/gryphon-playground-tap/commit/8e05f99fcb32bc1386c0a96a1a11ae65dce979bc))

## [0.7.0](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.6.7...v0.7.0) (2026-11-29)


### ⚠ BREAKING CHANGES

* needs TAP >= 0.6.0.

### Features

* restamp the corpus at the TAP 0.6.0 record floors and raise requires_tap ([1f2a325](https://github.com/unified-systems-com/gryphon-playground-tap/commit/1f2a325af35feb759f297dd777f06177a8389750))


### Bug Fixes

* **boot:** pin grid_fixtures v0.4.0 (the 0.6.0 reset) in all three records ([b78996a](https://github.com/unified-systems-com/gryphon-playground-tap/commit/b78996a5f2b2ca63ad40dde62d5b05220c94f215))

## [0.6.7](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.6.6...v0.6.7) (2026-11-25)


### Bug Fixes

* **boot:** ci record's grid_fixtures commit matches v0.3.6 ([dbeea62](https://github.com/unified-systems-com/gryphon-playground-tap/commit/dbeea6220b4e6cc328cc977722b1086ff760a2af))
* **boot:** pin grid_fixtures v0.3.6 (GRIFT format "1") in all three records ([afdc32c](https://github.com/unified-systems-com/gryphon-playground-tap/commit/afdc32ca61eaa8dc20ce7f7ed7f697836b044379))
* **boot:** pin grid_fixtures v0.3.6 (GRIFT format "1") in all three records ([91371ca](https://github.com/unified-systems-com/gryphon-playground-tap/commit/91371cac3327af403cd0ea3e68635503858f27fd))

## [0.6.6](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.6.5...v0.6.6) (2026-11-25)


### Bug Fixes

* **grift:** seed fuzz graphs with the format "1" header from build_header ([666a7b8](https://github.com/unified-systems-com/gryphon-playground-tap/commit/666a7b8aeb9325cffadb2b6fa62a7c493f409ab9))
* **grift:** seed fuzz graphs with the format "1" header from build_header ([c71c7e2](https://github.com/unified-systems-com/gryphon-playground-tap/commit/c71c7e23f2d5226f56f12d43787314d45f1eae4c))

## [0.6.5](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.6.4...v0.6.5) (2026-11-24)


### Bug Fixes

* move onto core v0.4.9 and restamp the wildcard-edge fixtures ([e327ec4](https://github.com/unified-systems-com/gryphon-playground-tap/commit/e327ec4fb4d4948fb34f044342f78c50b94bc97d))
* regenerate the Gridkin oracles and restamp GRIFT for core v0.4.9 ([d367986](https://github.com/unified-systems-com/gryphon-playground-tap/commit/d36798620dc195e4c3ae94a2286488ac353a1757))
* regenerate the Gridkin oracles for the spine copies and restamp GRIFT at format "1" ([43414ae](https://github.com/unified-systems-com/gryphon-playground-tap/commit/43414aeb2fb1048ea278e11a765e8dfd14e41400))

## [0.6.4](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.6.3...v0.6.4) (2026-11-20)


### Features

* **dimensions:** seed the zone dimension; Gridkin snapshots for UUID-keyed dimensions ([7166f56](https://github.com/unified-systems-com/gryphon-playground-tap/commit/7166f560c47d56158c4f4615907b5615cc698c83))
* **dimensions:** seed the zone dimension; Gridkin snapshots for UUID-keyed dimensions ([647679c](https://github.com/unified-systems-com/gryphon-playground-tap/commit/647679caabd7e8025c3fb04b01af21442b5391c8))


### Bug Fixes

* **gridkin:** a snapshot holds the fixture's rows, not the grid's resident ones ([b80f3e0](https://github.com/unified-systems-com/gryphon-playground-tap/commit/b80f3e02ed1022f66e66c5331788c98c3364257f))
* **gridkin:** the oracle models the nodes already on the grid ([22dd9fe](https://github.com/unified-systems-com/gryphon-playground-tap/commit/22dd9fe44693d46410e1edd61cea1f0444d90b52))

## [0.6.3](https://github.com/unified-systems-com/gryphon-playground-tap/compare/v0.6.2...v0.6.3) (2026-10-30)


### Features

* **gridkin:** MIN and MAX scenarios, oracle and fuzz coverage ([#49](https://github.com/unified-systems-com/gryphon-playground-tap/issues/49)) ([8f47fd7](https://github.com/unified-systems-com/gryphon-playground-tap/commit/8f47fd77ded131c6ca74314e88786e625564f5ba))
* **gridkin:** negative-offset and hours-parameter scenarios; oracle refuses an unbound temporal base ([089dbaf](https://github.com/unified-systems-com/gryphon-playground-tap/commit/089dbaf6eaf28bd2e0610cb043f7029f99f14a64))
* **gridkin:** node-only COUNT, MIN and MAX scenarios and fuzz coverage [via rampart-pg] ([#50](https://github.com/unified-systems-com/gryphon-playground-tap/issues/50)) ([17c8e46](https://github.com/unified-systems-com/gryphon-playground-tap/commit/17c8e46c81e18c023af4e9eb8907ac371c9be91a))
* **gridkin:** temporal offset scenarios, scenario clock, oracle and fuzz coverage ([c336507](https://github.com/unified-systems-com/gryphon-playground-tap/commit/c3365071ae00899a7227364518955fce0431d344))
* **gridkin:** temporal offset scenarios, scenario clock, oracle and fuzz coverage [via gryphon-date-arith] ([402d780](https://github.com/unified-systems-com/gryphon-playground-tap/commit/402d7808f061a4d3f713e0d6eb65562126fba7d8))
* **gridkin:** the oracle refuses a RETURN item no MATCH clause binds [via gryphon-date-arith] ([d3a5544](https://github.com/unified-systems-com/gryphon-playground-tap/commit/d3a5544b71af9bf4cb9b2105cbd6a9232f8dabb2))
* **gridkin:** the oracle refuses a RETURN item no MATCH clause binds; rejection scenarios ([aefa486](https://github.com/unified-systems-com/gryphon-playground-tap/commit/aefa4869fd3e1064d499277a2c242ed19dd14672))
* **gridkin:** the oracle refuses a WHERE leaf no MATCH clause binds [via gryphon-date-arith] ([1870363](https://github.com/unified-systems-com/gryphon-playground-tap/commit/18703638231fb489c452411e47b85d592ea83bcf))
* **gridkin:** the oracle refuses a WHERE leaf no MATCH clause binds; rejection scenarios ([89b4645](https://github.com/unified-systems-com/gryphon-playground-tap/commit/89b4645c229940bd8aff2f35cd2458b38b0210ed))


### Bug Fixes

* **ci:** drop the stale contents: write grant past tap[#822](https://github.com/unified-systems-com/gryphon-playground-tap/issues/822) ([#45](https://github.com/unified-systems-com/gryphon-playground-tap/issues/45)) ([924f937](https://github.com/unified-systems-com/gryphon-playground-tap/commit/924f9378bce562d87bde2f21a29ab7501f757f0a))
* **ci:** restore contents: read on the plugin-ci caller job ([6e7e929](https://github.com/unified-systems-com/gryphon-playground-tap/commit/6e7e92958b4610b1eabc58c107dbb323a595f9bf))
* **ci:** restore contents: read on the plugin-ci caller job [via bom-bom] ([04f9e63](https://github.com/unified-systems-com/gryphon-playground-tap/commit/04f9e638fb64909c25e1b106e57306d207cc04d4))
* **gridkin:** registry redaction survives non-literal params; lock duplicate-key and bare dimension behaviour [via codex-security] ([#57](https://github.com/unified-systems-com/gryphon-playground-tap/issues/57)) ([dea3506](https://github.com/unified-systems-com/gryphon-playground-tap/commit/dea35068cb36d5e8b569812d614505a2a38bd62a))
* **nightly:** the CODEOWNERS this comment cited was removed today ([9e22380](https://github.com/unified-systems-com/gryphon-playground-tap/commit/9e223809316e2e9afa68003d4b7fc4f034efdd50))
