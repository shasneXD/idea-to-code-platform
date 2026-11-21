from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "development"
    checkpoint_backend: str = "sqlite"
    checkpoint_sqlite_path: str = ".idea-to-code/checkpoints.sqlite"
    web_origin: str = "http://localhost:5173"
    database_url: str = "postgresql://idea:idea@localhost:5432/idea_to_code"
    openai_api_key: str | None = None
    openai_model: str = "gpt-4.1-mini"
    jira_base_url: str | None = "https://snehaworkmail1998.atlassian.net"
    jira_email: str | None = None
    jira_api_token: str | None = None
    jira_project_key: str | None = "SCRUM"
    jira_issue_type_epic: str = "Epic"
    jira_issue_type_story: str = "Story"
    jira_issue_type_task: str = "Subtask"

    @field_validator("jira_base_url", mode="before")
    @classmethod
    def default_empty_jira_url(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else "https://snehaworkmail1998.atlassian.net"

    @field_validator("jira_project_key", mode="before")
    @classmethod
    def default_empty_jira_project(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else "SCRUM"

    @property
    def jira_configured(self) -> bool:
        return all((self.jira_base_url, self.jira_email, self.jira_api_token, self.jira_project_key))

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
from pydantic import field_validator
from pydantic_settings import BaseSettings, SettingsConfigDict


class Settings(BaseSettings):
    app_env: str = "development"
    web_origin: str = "http://localhost:5173"
    database_url: str = "postgresql://idea:idea@localhost:5432/idea_to_code"
    openai_api_key: str | None = None
    openai_model: str = "gpt-4.1-mini"
    jira_base_url: str | None = "https://snehaworkmail1998.atlassian.net"
    jira_email: str | None = None
    jira_api_token: str | None = None
    jira_project_key: str | None = "SCRUM"
    jira_issue_type_epic: str = "Epic"
    jira_issue_type_story: str = "Story"
    jira_issue_type_task: str = "Subtask"

    @field_validator("jira_base_url", mode="before")
    @classmethod
    def default_empty_jira_url(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else "https://snehaworkmail1998.atlassian.net"

    @field_validator("jira_project_key", mode="before")
    @classmethod
    def default_empty_jira_project(cls, value: str | None) -> str | None:
        return value.strip() if isinstance(value, str) and value.strip() else "SCRUM"

    @property
    def jira_configured(self) -> bool:
        return all((self.jira_base_url, self.jira_email, self.jira_api_token, self.jira_project_key))

    model_config = SettingsConfigDict(env_file=".env", extra="ignore")


settings = Settings()
