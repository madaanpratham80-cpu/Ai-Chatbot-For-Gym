# AI Chatbot CRM Integration

A scalable, white-label AI chatbot designed to capture leads through a conversational interface and automatically save the structured data directly into a Google Sheets CRM.

## Overview

This application serves as a backend webhook that handles conversational state management. Rather than expecting a user to provide all their information at once, the bot guides them through a step-by-step data collection process (e.g., Name, Phone, Address, Goal). Once all required data points are collected, the payload is pushed to a Google Sheet, and the AI generates a customized, personalized closing message based on the user's inputs.

The architecture is highly modular and configuration-driven, making it suitable for commercialization and deployment across multiple clients with zero code changes required.

## Features

* **White-Label Ready:** All business logic, questions, and system prompts are abstracted into a single `config.json` file.
* **Conversational State Machine:** Built-in session management tracks user progress and asks questions sequentially.
* **Google Sheets Integration:** Automatically syncs completed lead profiles to a designated Google Sheet.
* **LLM Integration via Groq:** Utilizes the Groq API (currently configured for Llama 4 Scout) to generate dynamic, contextual responses.
* **Secure Setup:** Separates sensitive API credentials using environment variables.

## Prerequisites

* Python 3.8+
* A Groq API Key
* A Google Cloud Service Account with Google Sheets API and Google Drive API enabled.
* A `credentials.json` file generated from your Google Cloud Service Account.

## Setup & Installation

1. **Clone the repository:**
   ```bash
   git clone https://github.com/madaanpratham80-cpu/Ai-Chatbot-For-Gym.git
   cd Ai-Chatbot-For-Gym
   ```

2. **Set up a virtual environment (Recommended):**
   ```bash
   python3 -m venv .venv
   source .venv/bin/activate
   ```

3. **Install dependencies:**
   Ensure you have the required packages installed. You can install them via pip:
   ```bash
   pip install flask groq gspread oauth2client python-dotenv requests
   ```

4. **Configure Environment Variables:**
   Copy the example environment file and add your Groq API key:
   ```bash
   cp .env.example .env
   ```
   Edit the `.env` file to include your actual API key:
   ```env
   GROQ_API_KEY=your_actual_api_key_here
   ```

5. **Configure Google Sheets Access:**
   * Place your Google Service Account `credentials.json` in the root directory.
   * Create a Google Sheet.
   * Share the Google Sheet with the client email address found inside your `credentials.json` file, granting it "Editor" access.
   * Update the `spreadsheet_name` in `config.json` to match the exact name of your Google Sheet.

6. **Customize for a Client:**
   Open `config.json` to customize the business name, the questions asked during the flow, the target Google Sheet, and the AI system prompt.

## Usage

### Running the Webhook Server

Start the Flask application:

```bash
python app.py
```
The server will start locally on port 5000. 

### Testing the Bot

A simulation script is provided to test the multi-turn conversational flow without needing to connect a frontend interface (like WhatsApp or a web widget).

In a separate terminal, run:

```bash
python test_webhook.py
```

This will simulate two users interacting with the bot and will automatically populate your configured Google Sheet upon completion.
