{ pkgs, ... }: {

	programs.git = {
		enable = true;
		lfs.enable = true;
		settings = {
			user = {
				name = "DeathSy";
				email = "ks.srikittichai@gmail.com";
			};
			init = { defaultBranch = "main"; };
			push = { autoSetupRemote = true; };
			# Bare repos only with --git-dir: a bare-repo-shaped folder a worker planted can't run its
			# fsmonitor/hooks when a shell prompt runs git inside it (pi-sandboxed).
			safe = { bareRepository = "explicit"; };
		};
	};
}
