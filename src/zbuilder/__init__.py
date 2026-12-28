import warnings

# ansible imports the DSA key types as soon as its cli is loaded, and
# cryptography >= 51 warns about it. Nothing zbuilder can fix. The filter lives
# here because it has to be in place before anything imports ansible.
warnings.filterwarnings(
    "ignore",
    message="DSA is deprecated",
    module=r"ansible\._internal\._ssh\._ssh_agent",
)
