"""The backend suite's fixtures (moto tables, no real AWS) for the models here."""
import os

# moto intercepts the AWS endpoints, not a configured one. CI's local-mode job
# points DynamoDB at DynamoDB Local for every step, and a developer may point it
# at their own: the models empty every table they see, so no configured endpoint
# may reach them. Before the plugin below creates any client.
for _name in [n for n in os.environ if n.startswith("AWS_ENDPOINT_URL")]:
    del os.environ[_name]
os.environ["AWS_IGNORE_CONFIGURED_ENDPOINT_URLS"] = "true"  # ~/.aws/config too

pytest_plugins = ["tests.conftest"]
