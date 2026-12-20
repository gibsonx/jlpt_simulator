import os
from dotenv import load_dotenv
from langchain_openai import ChatOpenAI,AzureChatOpenAI

load_dotenv()

### OpenRouter models #####
OPENROUTER_CONFIG = {
    "base_url": "http://48.217.64.75:4000",
    "api_key": os.environ.get("OPENROUTER_API_KEY"),
    "default_headers": {
        "HTTP-Referer": "https://jlpt-simulator.dev",
        "X-Title": "your project name",
    }
}

openrouter_gpt_llm = ChatOpenAI(
    model="gpt-6.1-terra",
    temperature=0.1,
    **OPENROUTER_CONFIG
)

openrouter_gpt_mini_llm = ChatOpenAI(
    model="gpt-6-luna",
    temperature=0.1,
    **OPENROUTER_CONFIG
)

openrouter_claude_llm = ChatOpenAI(
    model="claude-sonnet-4.6",
    temperature=0.1,
    base_url="http://48.217.64.75:4000",
    api_key=os.environ.get("OPENROUTER_API_KEY"),
)

### Azure models ######
azure_gpt_llm = ChatOpenAI(
    model="gpt-6-luna",
    temperature=0.1,
    **OPENROUTER_CONFIG
)

azure_gpt_mini_llm = ChatOpenAI(
    model="gpt-6-luna",
    temperature=0.1,
    **OPENROUTER_CONFIG
)

azure_gpt_chat_llm = ChatOpenAI(
    model="gpt-6-luna",
    temperature=0.1,
    **OPENROUTER_CONFIG
)


### Actrive Model ###
gen_outline_llm = openrouter_gpt_llm
gen_llm = openrouter_gpt_llm
ref_llm = openrouter_gpt_llm
format_llm = openrouter_gpt_llm
chat_llm = openrouter_gpt_mini_llm
