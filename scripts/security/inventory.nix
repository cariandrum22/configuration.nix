{ ref, host }:
let
  flake = builtins.getFlake ref;
  inherit (flake.nixosConfigurations.${host}) config pkgs;
  inherit (pkgs) lib;
  system = pkgs.stdenv.hostPlatform.system;
  stable = flake.inputs.nixpkgs.legacyPackages.${system};
  inspect =
    value:
    let
      result = builtins.tryEval (builtins.deepSeq value value);
    in
    if result.success then result.value else null;
  describe = pkg: {
    name = inspect (pkg.pname or pkg.name);
    version = inspect (pkg.version or null);
    advisories = inspect (pkg.meta.knownVulnerabilities or [ ]);
    outputs = inspect (map (name: pkg.${name}.outPath) (pkg.outputs or [ "out" ]));
  };
  watched = {
    inherit (pkgs)
      cloud-hypervisor
      libvirt
      openssl
      openvpn
      pam
      polkit
      samba
      sudo
      wireguard-tools
      ;
    qemu = config.virtualisation.libvirtd.qemu.package;
    nix = config.nix.package;
    openssh = config.services.openssh.package;
    docker = config.virtualisation.docker.package;
  }
  // lib.optionalAttrs config.boot.kernel.enable {
    linux = config.boot.kernelPackages.kernel;
  };
in
{
  # Evaluate advisories independently so a refused build still leaves evidence.
  watch = {
    selected = builtins.mapAttrs (_: describe) watched;
    beforeOverrides = builtins.mapAttrs (name: _: describe stable.${name}) watched;
  };
  toplevel = config.system.build.toplevel;
}
