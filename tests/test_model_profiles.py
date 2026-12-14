"""The model profiles a deployment declares, in the env or in a TOML file."""

from collections.abc import Callable, Iterator
from pathlib import Path

import pytest
from pydantic import ValidationError

from openscientist.exceptions import ModelProfileUnavailableError
from openscientist.settings import JobProfile, ProviderSettings, Settings, get_settings
from tests.test_provider_vertex import service_account_key

PROFILES_FILE = "OPENSCIENTIST_MODEL_PROFILES_FILE"
PROVIDER_VARIABLES = tuple(
    info.alias for info in ProviderSettings.model_fields.values() if info.alias
)


@pytest.fixture
def bare_env(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """No provider variable in the env and no .env in the working directory."""
    monkeypatch.chdir(tmp_path)
    for name in PROVIDER_VARIABLES:
        monkeypatch.delenv(name, raising=False)


@pytest.fixture
def profiles_file(
    bare_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> Callable[[str], Path]:
    """Write a profiles file and point the env at it."""

    def write(text: str) -> Path:
        path = tmp_path / "profiles.toml"
        path.write_text(text, encoding="utf-8")
        monkeypatch.setenv(PROFILES_FILE, str(path))
        return path

    return write


def test_without_the_file_the_env_is_one_default_profile(
    bare_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENSCIENTIST_PROVIDER", "anthropic")
    monkeypatch.setenv("OPENSCIENTIST_MODEL", "claude-sonnet-4-6")
    monkeypatch.setenv("ANTHROPIC_CHAT_MODEL", "claude-haiku-4-5")
    monkeypatch.setenv("ANTHROPIC_SMALL_FAST_MODEL", "claude-haiku-4-5")

    settings = Settings()

    [profile] = settings.model_profiles
    assert profile.id == "default"
    assert profile.models == ("claude-sonnet-4-6", "claude-haiku-4-5")
    assert settings.provider is profile.settings
    assert settings.provider.anthropic_chat_model == "claude-haiku-4-5"


def test_the_first_table_is_the_starting_provider(profiles_file: Callable[[str], Path]) -> None:
    profiles_file(
        """
        [profiles.local]
        label = "Local Qwen"
        OPENSCIENTIST_PROVIDER = "vllm"
        VLLM_BASE_URL = "http://gpu:8000/v1"
        models = ["qwen3-coder", "qwen3-small"]

        [profiles.laptop]
        OPENSCIENTIST_PROVIDER = "ollama"
        models = ["llama3"]
        """
    )

    settings = Settings()

    assert [profile.id for profile in settings.model_profiles] == ["local", "laptop"]
    assert [profile.label for profile in settings.model_profiles] == ["Local Qwen", "laptop"]
    assert settings.provider.provider_id == "vllm"
    assert settings.provider.vllm_base_url == "http://gpu:8000/v1"


def test_the_main_model_starts_as_the_first_declared_one(
    profiles_file: Callable[[str], Path],
) -> None:
    profiles_file(
        """
        [profiles.local]
        OPENSCIENTIST_PROVIDER = "vllm"
        models = ["qwen3-coder", "qwen3-small"]

        [profiles.chosen]
        OPENSCIENTIST_PROVIDER = "vllm"
        OPENSCIENTIST_HARNESS = "omp"
        OPENSCIENTIST_MODEL = "qwen3-small"
        ANTHROPIC_CHAT_MODEL = "qwen3-coder"
        models = ["qwen3-coder", "qwen3-small"]
        """
    )

    local, chosen = Settings().model_profiles

    assert local.settings.model == "qwen3-coder"
    assert local.settings.anthropic_chat_model is None
    assert chosen.settings.model == "qwen3-small"
    assert chosen.settings.anthropic_chat_model == "qwen3-coder"
    assert chosen.settings.harness == "omp"


@pytest.fixture
def registry(profiles_file: Callable[[str], Path]) -> Iterator[None]:
    """A live registry holding one profile, ``local``."""
    profiles_file(
        """
        [profiles.local]
        OPENSCIENTIST_PROVIDER = "vllm"
        VLLM_BASE_URL = "http://gpu:8000/v1"
        OPENSCIENTIST_MODEL = "qwen3-coder"
        ANTHROPIC_CHAT_MODEL = "qwen3-small"
        models = ["qwen3-coder", "qwen3-small"]
        """
    )
    get_settings.cache_clear()
    yield
    get_settings.cache_clear()


def test_a_job_runs_on_the_models_and_harness_it_recorded(registry: None) -> None:
    recorded = {"model": "qwen3-small", "anthropic_chat_model": None, "harness": "omp"}

    settings = JobProfile(profile_id="local", recorded=recorded).settings()

    assert settings.vllm_base_url == "http://gpu:8000/v1"
    assert settings.model == "qwen3-small"
    assert settings.anthropic_chat_model is None
    assert settings.harness == "omp"


def test_a_job_from_before_the_record_takes_the_profile(registry: None) -> None:
    settings = JobProfile(profile_id="local", recorded={}).settings()

    assert settings.model == "qwen3-coder"
    assert settings.anthropic_chat_model == "qwen3-small"


def test_a_job_on_a_removed_profile_cannot_run(registry: None) -> None:
    with pytest.raises(ModelProfileUnavailableError):
        JobProfile(profile_id="retired", recorded={}).settings()


def test_a_profile_reads_nothing_beyond_its_table(
    profiles_file: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    # Compose hands the web every mounted-path variable, empty when unused.
    monkeypatch.setenv("OLLAMA_BASE_URL", "")
    profiles_file(
        """
        [profiles.keyed]
        OPENSCIENTIST_PROVIDER = "vllm"
        VLLM_API_KEY = "vllm-secret"
        models = ["qwen3-coder"]

        [profiles.open]
        OPENSCIENTIST_PROVIDER = "vllm"
        models = ["qwen3-coder"]

        [profiles.laptop]
        OPENSCIENTIST_PROVIDER = "ollama"
        models = ["llama3"]
        """
    )

    keyed, open_profile, laptop = Settings().model_profiles

    assert keyed.settings.vllm_api_key == "vllm-secret"
    assert open_profile.settings.vllm_api_key is None
    assert laptop.settings.ollama_base_url == "http://localhost:11434/v1"


def test_a_provider_variable_in_the_env_is_refused_next_to_the_file(
    profiles_file: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles_file('[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = ["llama3"]\n')
    monkeypatch.setenv("ANTHROPIC_API_KEY", "sk-ant-forgotten")

    with pytest.raises(ValidationError) as caught:
        Settings()

    message = str(caught.value)
    assert "ANTHROPIC_API_KEY" in message
    assert PROFILES_FILE in message
    assert "sk-ant-forgotten" not in message


def test_a_provider_variable_in_the_env_file_is_refused_next_to_the_file(
    profiles_file: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    profiles_file('[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = ["llama3"]\n')
    (tmp_path / ".env").write_text("OPENSCIENTIST_PROVIDER=anthropic\n", encoding="utf-8")
    monkeypatch.setitem(ProviderSettings.model_config, "env_file", ".env")

    with pytest.raises(ValidationError, match="OPENSCIENTIST_PROVIDER"):
        Settings()


def test_the_github_token_is_read_from_the_env_next_to_the_file(
    profiles_file: Callable[[str], Path], monkeypatch: pytest.MonkeyPatch
) -> None:
    profiles_file('[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = ["llama3"]\n')
    monkeypatch.setenv("GITHUB_TOKEN", "ghp_skills")

    assert Settings().skill_sync.github_token == "ghp_skills"


@pytest.mark.parametrize(
    ("text", "expected"),
    [
        ("", "declares no [profiles.<id>] table"),
        ('default = "local"\n', "unknown top-level key default"),
        ("[profiles]\nlocal = 3\n", "profile local is not a table"),
        (
            '[profiles."two words"]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = ["llama3"]\n',
            "profile id 'two words'",
        ),
        (
            '[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\n',
            "profile local declares no models",
        ),
        (
            '[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = []\n',
            "profile local declares no models",
        ),
        (
            '[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = ["llama3", "llama3"]\n',
            "profile local declares llama3 twice",
        ),
        (
            '[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = ["llama3"]\n'
            'OLAMA_BASE_URL = "http://gpu:11434/v1"\n',
            "profile local has unknown keys OLAMA_BASE_URL",
        ),
        (
            '[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = ["llama3"]\n'
            'GITHUB_TOKEN = "ghp"\n',
            "profile local has unknown keys GITHUB_TOKEN",
        ),
        (
            '[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = ["llama3"]\n'
            'ANTHROPIC_CHAT_MODEL = "mistral"\n',
            "profile local sets ANTHROPIC_CHAT_MODEL to mistral, which is not one of its models",
        ),
        (
            '[profiles.local]\nOPENSCIENTIST_PROVIDER = "olama"\nmodels = ["llama3"]\n',
            "profile local: Unknown provider",
        ),
        (
            '[profiles.direct]\nOPENSCIENTIST_PROVIDER = "anthropic"\nANTHROPIC_API_KEY = "k"\n'
            'models = ["claude-sonnet-4-6", "gpt-5"]\n',
            "profile direct: ",
        ),
        (
            '[profiles.local]\nOPENSCIENTIST_PROVIDER = "ollama"\nmodels = ["llama3"]\n'
            'AZURE_OPENAI_STREAM_MAX_RETRIES = "many"\n',
            "profile local: AZURE_OPENAI_STREAM_MAX_RETRIES",
        ),
        (
            '[profiles.gcp]\nOPENSCIENTIST_PROVIDER = "vertex"\n'
            'models = ["claude-sonnet-4-5@20250929"]\nGOOGLE_APPLICATION_CREDENTIALS_JSON = "{}"\n',
            "profile gcp sets GOOGLE_APPLICATION_CREDENTIALS_JSON, which only a profile created "
            "in the admin page holds. Name the key file with GOOGLE_APPLICATION_CREDENTIALS.",
        ),
        ("[profiles.local\n", "is not valid TOML"),
    ],
)
def test_a_wrong_profiles_file_refuses_to_start(
    profiles_file: Callable[[str], Path], text: str, expected: str
) -> None:
    profiles_file(text)

    with pytest.raises(ValidationError) as caught:
        Settings()

    assert expected in str(caught.value)


def test_a_missing_profiles_file_refuses_to_start(
    bare_env: None, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv(PROFILES_FILE, str(tmp_path / "absent.toml"))

    with pytest.raises(ValidationError, match="cannot be read"):
        Settings()


def test_a_service_account_key_in_the_env_refuses_to_start(
    bare_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("OPENSCIENTIST_PROVIDER", "vertex")
    monkeypatch.setenv("GOOGLE_APPLICATION_CREDENTIALS_JSON", service_account_key())

    with pytest.raises(ValidationError) as caught:
        Settings()

    assert (
        "The env sets GOOGLE_APPLICATION_CREDENTIALS_JSON, which only a profile created in the "
        "admin page holds. Name the key file with GOOGLE_APPLICATION_CREDENTIALS."
    ) in str(caught.value)


def test_an_empty_profiles_file_variable_reads_the_env(
    bare_env: None, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Compose sets the variable empty when no file is mounted.
    monkeypatch.setenv(PROFILES_FILE, "")
    monkeypatch.setenv("OPENSCIENTIST_PROVIDER", "ollama")

    [profile] = Settings().model_profiles

    assert profile.id == "default"
    assert profile.settings.provider_id == "ollama"
