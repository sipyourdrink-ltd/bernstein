## An idle shutdown request ends when the agent resumes work

After an agent with a silent log was asked to shut down, the request stayed on
record even if the agent went back to work. The next reason to recycle it then
killed it without the 30-second grace period. The request is now withdrawn as
soon as the log or the agent's checkout moves again, and a later reason starts
its own grace period. An agent that has already read the signal may still exit.
