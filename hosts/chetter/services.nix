{ lib, pkgs, ... }:

{
  services = {
    # SSH command sessions skip the login shell's interactive startup file.
    openssh.extraConfig = lib.mkAfter ''
      Match User claude
        SetEnv SSH_AUTH_SOCK=/run/user/1001/dotfiles-agents/current/ssh
    '';

    keybase.enable = true;
    pcscd.enable = true;

    udev.packages = [
      pkgs.amazon-ec2-utils
      pkgs.yubikey-personalization
      pkgs.ledger-udev-rules
    ];

    locate = {
      enable = true;
      package = pkgs.plocate;
    };
  };
}
