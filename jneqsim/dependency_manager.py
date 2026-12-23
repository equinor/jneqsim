import logging
import tempfile
import urllib.error
import urllib.request
import zipfile
from pathlib import Path

from .jar_cache import JARCacheManager


class NeqSimDependencyManager:
    """Manages NeqSim JAR dependencies from GitHub releases"""

    def __init__(
        self, logger: logging.Logger | None = None, config: dict | None = None, cache_dir: Path | None = None
    ):
        """Initialize Neqsim Dependency Manager

        Args:
            logger (logging.Logger | None): Logger instance for logging or None
            config (dict | None): Configuration dictionary (from yaml) or None
            cache_dir (Optional[Path], optional): Directory for caching JAR versions, defaults to ~/.jneqsim/cache
        """
        if cache_dir is None:
            cache_dir = Path.home() / ".jneqsim" / "cache"

        self.cache_dir = cache_dir
        self.cache_dir.mkdir(parents=True, exist_ok=True)

        if config is None:
            from jneqsim.common.load_config import load_config

            config_path = Path(__file__).parent / "common" / "config.yaml"
            config = load_config(config_path)
        self.config = config
        if logger is None:
            from jneqsim.common.setup_logging import setup_logging

            logger = setup_logging(self.config)
        self.logger = logger

        # Initialize cache manager
        self.cache_manager = JARCacheManager(self.cache_dir, self.config, self.logger)

    def _get_jar_patterns(self, java_version: int) -> list[str]:
        """Get list of JAR filename patterns to try for a given Java version.

        Convention:
            - From NeqSim 4.0 the standalone Java 17+ jar is
            `neqsim-{version}-shaded.jar`.
            - Up to NeqSim 3.x the standalone jar for the newest Java is the
            unsuffixed `neqsim-{version}.jar`. Some of those releases contain
            Java 21 bytecode, so it is never offered to Java 17.
            - Older Java versions get a `-Java{N}` suffix, e.g.
            `neqsim-{version}-Java8.jar`, `-Java11.jar`, `-Java17.jar`.
        """
        github_config = self.config["neqsim"]["sources"]["github"]
        assets = github_config["assets"]
        shaded = assets.get("shaded", "neqsim-{version}-shaded.jar")
        unsuffixed = assets.get("java21", "neqsim-{version}.jar")

        if java_version < 11:
            raise ValueError("Java 11 or newer is required")
        # Try explicit -Java11 first, fall back to Java8 jar (backward compatible)
        if java_version == 11:
            return [assets.get("java11", "neqsim-{version}-Java11.jar"), assets["java8"]]
        # Try shaded, then explicit -Java17, then Java8 jar (backward compatible)
        if java_version == 17:
            return [shaded, assets.get("java17", "neqsim-{version}-Java17.jar"), assets["java8"]]
        # Try shaded, fall back to the unsuffixed jar of older releases
        if java_version >= 21:
            return [shaded, unsuffixed]

        raise ValueError(f"Unsupported Java version: {java_version}")

    @staticmethod
    def _require_standalone_jar(jar_path: Path) -> None:
        """Raise if the JAR is thin, i.e. has no classes outside the neqsim package"""
        with zipfile.ZipFile(jar_path) as jar:
            names = jar.namelist()
        if not any(name.endswith(".class") and not name.startswith(("neqsim/", "META-INF/")) for name in names):
            raise RuntimeError(f"{jar_path.name} does not bundle its dependencies")

    def _get_jar_from_github(self, version: str, java_version: int) -> Path:
        """Download JAR from GitHub releases with fallback support and caching"""
        github_config = self.config["neqsim"]["sources"]["github"]

        # Check cache first
        cached_jar = self.cache_manager.get_cached_jar(version, java_version)
        if cached_jar:
            return cached_jar

        patterns_to_try = self._get_jar_patterns(java_version)

        # Try each pattern until one succeeds
        final_error = None
        for i, asset_pattern in enumerate(patterns_to_try):
            jar_filename = asset_pattern.format(version=version)
            url = f"{github_config['base_url']}/v{version}/{jar_filename}"

            # Create temporary directory for download
            with tempfile.TemporaryDirectory(prefix="jneqsim_") as temp_dir_str:
                temp_dir = Path(temp_dir_str)
                downloaded_jar = temp_dir / jar_filename

                try:
                    is_fallback = i > 0
                    if self.config["logging"]["show_progress"]:
                        if is_fallback:
                            self.logger.info(f"Trying fallback: {jar_filename} for Java {java_version}...")
                        else:
                            self.logger.info(f"Downloading {jar_filename} for Java {java_version}...")

                    with urllib.request.urlopen(url) as response:  # noqa: S310
                        content = response.read()

                    downloaded_jar.write_bytes(content)

                    self._require_standalone_jar(downloaded_jar)

                    if asset_pattern == github_config["assets"]["java8"]:
                        self.logger.warning(
                            f"Using fallback JAR '{jar_filename}' for Java {java_version}. "
                            f"Java {java_version}-specific version not available."
                        )
                    else:
                        self.logger.info(f"Downloaded from GitHub: {downloaded_jar.name}")

                    # Cache the downloaded JAR
                    try:
                        cached_jar = self.cache_manager.cache_jar(downloaded_jar, version, java_version)
                    except Exception as cache_exc:
                        final_error = cache_exc
                        self.logger.error(f"Failed to cache downloaded JAR: {cache_exc}")
                        # Try fallback if available
                        continue
                    return cached_jar

                except urllib.error.HTTPError as e:
                    if e.code == 404:
                        final_error = e
                        self.logger.debug(f"JAR not found: {jar_filename} (trying fallback...)")
                        continue  # Try next pattern
                    else:
                        # For other HTTP errors, fail immediately
                        self.logger.error(f"HTTP error downloading from GitHub: {e}")
                        raise RuntimeError(f"Could not download NeqSim from GitHub: {e}") from e
                except Exception as e:
                    final_error = e
                    self.logger.error(f"Failed to download from GitHub: {e}")
                    # For non-HTTP errors, try fallback
                    continue

        error_msg = (
            f"Could not download NeqSim from GitHub for Java {java_version}: {final_error} \n"
            f"Tried patterns: {patterns_to_try}"
        )
        self.logger.error(error_msg)
        raise RuntimeError(error_msg) from final_error

    def resolve_dependency(self, java_version: int | None = None) -> Path:
        """
        Resolve NeqSim dependency

        Args:
            java_version: Java version, auto-detected if None

        Returns:
            Path to resolved JAR file
        """
        neqsim_version = self.config["neqsim"]["version"]
        if neqsim_version is None:
            raise ValueError("NeqSim version must be specified in config.yaml")

        java_version = self._resolve_java_version(java_version)

        # Download dependency
        jar_path = self._get_jar_from_github(neqsim_version, java_version)

        return jar_path

    def _resolve_java_version(self, java_version: int | None) -> int:
        """Resolve the Java version to use"""
        if java_version is not None:
            return java_version

        try:
            import jpype

            if jpype.isJVMStarted():
                return jpype.getJVMVersion()[0]
            else:
                raise RuntimeError("JVM is not started; cannot auto-detect Java version")
        except ImportError:
            raise RuntimeError("JPype is not available; cannot auto-detect Java version") from None

    @property
    def jar_cache_dir(self) -> Path:
        """Access to JAR cache directory for backward compatibility"""
        return self.cache_manager.jar_cache_dir
