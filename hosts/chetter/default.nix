# chetter - Physical headless machine configuration
{ inputs, pkgs, ... }:

{
  imports = [
    inputs.sops-nix.nixosModules.sops
    ../../modules/profiles/developer.nix
    ./hardware.nix
    ./boot.nix
    ./networking.nix
    ./even-terminal-wireguard.nix
    ./virtualisation.nix
    ./users.nix
    ./programs.nix
    ./security.nix
    ./services.nix
    ./staging-provisioning-vpn.nix
  ];

  modules = {
    # CPU-specific optimization
    system.nix.maxJobs = 28;

    services.securityCollection = {
      enable = true;
      allowedInterfaces = [
        "lo"
        "ens5"
      ];
      # Enable scheduling only after the manual host qualification.
      timer.enable = false;
    };

    profiles = {
      developer = {
        enable = true;
        languages = [
          "c"
          "nix"
        ];
        editor = "emacs";
        enableContainers = false;
        extraPackages = with pkgs; [
          yubico-pam
        ];
      };

      # Headless hosts do not need a desktop input method daemon.
      japanese.inputMethod = "none";
    };
  };
}
