# Solo las herramientas. Los paquetes salen de los lockfiles (`uv sync --frozen`, `pnpm install
# --frozen-lockfile` en web/), no de Nix.
{
  description =
    "CayiCriptoForge: investigación y trading algorítmico con NautilusTrader en Hyperliquid";

  inputs.nixpkgs.url = "github:NixOS/nixpkgs/nixos-unstable";

  outputs = { self, nixpkgs }:
    let
      systems = [ "x86_64-linux" "aarch64-linux" ];
      forAll = f: nixpkgs.lib.genAttrs systems (system: f nixpkgs.legacyPackages.${system});
    in
    {
      # El Rust de server/ (cayi-notify, el repartidor de avisos, y cayi-recorder, el grabador de
      # Hyperliquid): solo se compila aquí, en el sandbox de Nix (sin red ni $HOME), para que
      # ningún build.rs de una crate corra con el usuario de Cayi; por eso el devShell no lleva
      # cargo. Sale estático (musl) porque corre en un Debian sin Nix, y su checkPhase pasa los
      # tests. Las crates, de Cargo.lock, cada una con su checksum (README de cayi-notify).
      packages = forAll (pkgs:
        let
          tool = pname: dir: pkgs.pkgsStatic.rustPlatform.buildRustPackage {
            inherit pname;
            version = "0.1.0";
            src = pkgs.lib.fileset.toSource {
              root = dir;
              fileset = pkgs.lib.fileset.unions [
                (dir + "/Cargo.toml")
                (dir + "/Cargo.lock")
                (dir + "/src")
              ];
            };
            cargoLock.lockFile = dir + "/Cargo.lock";
            # El formato, también en la puerta; rustfmt solo lee el código, no compila nada.
            nativeCheckInputs = [ pkgs.rustfmt ];
            preCheck = "cargo fmt --check";
          };
        in
        {
          cayi-notify = tool "cayi-notify" ./server/cayi-notify;
          cayi-recorder = tool "cayi-recorder" ./server/cayi-recorder;
        });

      devShells = forAll (pkgs:
        let
          python = pkgs.python313;
          # Bibliotecas nativas que los wheels manylinux de PyPI (nautilus_trader, pyarrow,
          # numpy...) esperan en un sistema FHS. NixOS no tiene /usr/lib, así que van en
          # LD_LIBRARY_PATH.
          wheelLibs = with pkgs; [ stdenv.cc.cc.lib zlib ];
        in
        {
          default = pkgs.mkShell {
            name = "cayicriptoforge";
            packages = [
              python pkgs.uv pkgs.ruff pkgs.basedpyright pkgs.biome pkgs.git pkgs.nodejs pkgs.pnpm
              pkgs.gitleaks pkgs.openssl
              # El contrato de secretos, secretspec.toml: para quien envuelva un lanzamiento con
              # `secretspec run` (README, "Secretos"). Ningún script del repo lo llama.
              pkgs.secretspec
              # zstd, y flock y setsid de util-linux.
              pkgs.zstd pkgs.util-linux
            ];

            env = {
              # uv usa el intérprete de Nix y nunca descarga el suyo.
              UV_PYTHON = "${python}/bin/python3";
              UV_PYTHON_DOWNLOADS = "never";
              LD_LIBRARY_PATH = pkgs.lib.makeLibraryPath wheelLibs;
              # El wheel de ruff de PyPI es un binario para Linux genérico que NixOS no ejecuta;
              # check.sh usa este. La versión fijada en pyproject.toml, igual a la suya.
              RUFF = "${pkgs.ruff}/bin/ruff";
              # Lo mismo con el node que trae el wheel de basedpyright (nodejs-wheel-binaries).
              BASEDPYRIGHT = "${pkgs.basedpyright}/bin/basedpyright";
              # El mismo problema con el binario npm de biome; su lanzador (pnpm exec biome) respeta
              # esta variable. La versión fijada en web/package.json, igual a la suya.
              BIOME_BINARY = "${pkgs.biome}/bin/biome";
            };
          };
        });
    };
}
