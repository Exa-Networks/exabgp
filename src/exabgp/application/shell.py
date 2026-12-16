"""shell.py

Shell completion generation and installation utility.

Created on 2025-11-21.
Copyright (c) 2009-2025 Exa Networks. All rights reserved.
License: 3-clause BSD. (See the COPYRIGHT file)
"""

from __future__ import annotations

import argparse
import os
import sys
from pathlib import Path
from typing import NamedTuple

from exabgp.application import exabgpcli, healthcheck

# The first words `exabgp` accepts, in the order the completion scripts offer them. Any other
# first word is a configuration file for `server`, as it was in 4.x. A test holds this list,
# and each completion script, to the subparsers of main.arguments().
SUBCOMMANDS = (
    'version',
    'cli',
    'run',
    'healthcheck',
    'server',
    'env',
    'configuration',
    'migrate',
    'schema',
    'decode',
    'encode',
    'shell',
)


class _Option(NamedTuple):
    """One healthcheck option, as its completion needs it."""

    names: tuple[str, ...]  # '--name', '-n'
    help: str
    value: str  # '' for a flag, else 'command', 'file' or 'text'
    metavar: str
    repeat: bool  # given more than once, as --ip is


def _healthcheck_options() -> list[_Option]:
    """The options `exabgp healthcheck` accepts, read from its parser rather than written twice."""
    parser = argparse.ArgumentParser(add_help=False)
    healthcheck.setargs(parser)
    options = []
    for action in parser._actions:
        value = ''
        # nargs '?' (--syslog-facility) takes a value only when one follows: complete it as a flag
        if action.nargs not in (0, '?'):
            value = {'CMD': 'command', 'FILE': 'file'}.get(str(action.metavar), 'text')
        help_text = (action.help or '').replace('%%', '%')
        metavar = str(action.metavar or 'value').lower()
        repeat = isinstance(action, argparse._AppendAction)
        options.append(_Option(tuple(action.option_strings), help_text, value, metavar, repeat))
    assert options, 'healthcheck.setargs defines no option'
    return options


def _healthcheck_bash() -> str:
    options = _healthcheck_options()

    def taking(kind: str) -> str:
        return '|'.join(name for option in options if option.value == kind for name in option.names)

    every = ' '.join(name for option in options for name in option.names)
    return f"""        healthcheck)
            case "$prev" in
                {taking('command')})
                    _command
                    return 0
                    ;;
                {taking('file')})
                    _filedir
                    return 0
                    ;;
                {taking('text')})
                    # a value, with nothing to offer for it
                    return 0
                    ;;
                *)
                    COMPREPLY=($(compgen -W "{every} -h --help" -- "$cur"))
                    ;;
            esac
            ;;
"""


def _zsh_spec(option: _Option) -> str:
    described = option.help.replace("'", "'\\''").replace('[', '\\[').replace(']', '\\]')
    value = {'': '', 'command': ':command:_command_names', 'file': ':file:_files'}.get(
        option.value, f':{option.metavar}:'
    )
    # zsh joins the quoted pieces: '(-n --name)'{-n,--name}'[help]:name:' is one word per name
    names = option.names[0] if len(option.names) == 1 else '{' + ','.join(option.names) + '}'
    if option.repeat:
        prefix = "'*'"
    elif len(option.names) > 1:
        prefix = "'(" + ' '.join(option.names) + ")'"
    else:
        prefix = ''
    return f"{prefix}{names}'[{described}]{value}'"


def _healthcheck_zsh() -> str:
    specs = ["'(- *)'{-h,--help}'[Show help message]'"]
    specs.extend(_zsh_spec(option) for option in _healthcheck_options())
    lines = ' \\\n                '.join(specs)
    return f"""        healthcheck)
            _arguments \\
                {lines}
            ;;
"""


def _healthcheck_fish() -> str:
    lines = ['# healthcheck subcommand, from the options exabgp healthcheck defines']
    for option in _healthcheck_options():
        flags = []
        for name in option.names:
            if name.startswith('--'):
                flags.append(f'-l {name[2:]}')
            elif len(name) == 2:
                flags.append(f'-s {name[1:]}')
            else:
                flags.append(f'-o {name[1:]}')
        value = {'': '', 'command': " -r -a '(__fish_complete_command)'", 'file': ' -r -F'}.get(option.value, ' -r')
        described = option.help.replace('\\', '\\\\').replace("'", "\\'")
        condition = "'__fish_seen_subcommand_from healthcheck'"
        lines.append(f"complete -c exabgp -n {condition} {' '.join(flags)} -d '{described}'{value}")
    return '\n'.join(lines)


def detect_shell() -> str:
    """Auto-detect current shell from environment."""
    shell = os.environ.get('SHELL', '').lower()

    if 'bash' in shell:
        return 'bash'
    elif 'zsh' in shell:
        return 'zsh'
    elif 'fish' in shell:
        return 'fish'
    else:
        return 'bash'  # Default to bash if unknown


def get_completion_dest(shell: str) -> Path:
    """Get destination path for completion file."""
    home = Path.home()

    paths = {
        'bash': home / '.local/share/bash-completion/completions/exabgp',
        'zsh': home / '.zsh/completions/_exabgp',
        'fish': home / '.config/fish/completions/exabgp.fish',
    }

    return paths.get(shell) or paths['bash']


def get_activation_message(shell: str) -> str:
    """Get activation instructions for the shell."""
    messages = {
        'bash': 'source ~/.local/share/bash-completion/completions/exabgp',
        'zsh': """Add to ~/.zshrc:
    fpath=(~/.zsh/completions $fpath)
    autoload -Uz compinit && compinit
Then run: exec zsh""",
        'fish': 'Restart fish or run: exec fish',
    }

    return messages.get(shell) or messages['bash']


def generate_bash_completion() -> str:
    """Generate Bash completion script."""
    return """# Bash completion for exabgp
# Copyright (c) 2009-2025 Exa Networks. All rights reserved.
# License: 3-clause BSD.

_exabgp() {
    local cur prev words cword
    _init_completion || return

    local subcommands="version cli run healthcheck server env configuration migrate schema decode encode shell"
    local config_dirs="etc/exabgp /etc/exabgp"

    # If we're at the first argument position
    if [[ $cword -eq 1 ]]; then
        # Offer subcommands and .conf files (backward compatibility)
        local suggestions="$subcommands"

        # Add .conf files from current dir and standard locations
        for dir in . $config_dirs; do
            if [[ -d "$dir" ]]; then
                while IFS= read -r -d $'\\0' file; do
                    suggestions="$suggestions ${file%.conf}"
                done < <(find "$dir" -maxdepth 1 -name "*.conf" -print0 2>/dev/null)
            fi
        done

        COMPREPLY=($(compgen -W "$suggestions" -- "$cur"))
        # Also allow file completion
        _filedir conf
        return 0
    fi

    local subcommand="${words[1]}"

    # Check if first word is a subcommand or a config file (backward compat)
    if [[ ! " $subcommands " =~ " $subcommand " ]]; then
        # Treat as 'server' subcommand (4.x compatibility)
        subcommand="server"
    fi

    case "$subcommand" in
        version)
            # No options for version
            ;;

        cli)
            case "$prev" in
                --pipename)
                    # Complete pipe names (no specific suggestions)
                    ;;
                *)
                    COMPREPLY=($(compgen -W "--pipename --no-color -h --help" -- "$cur"))
                    ;;
            esac
            ;;

        run)
            case "$prev" in
                --pipename)
                    # Complete pipe names
                    ;;
                --batch)
                    _filedir
                    return 0
                    ;;
                *)
                    COMPREPLY=($(compgen -W "--pipename --pipe --socket --batch --no-color -h --help" -- "$cur"))
                    # If past options, don't complete further (user entering command)
                    ;;
            esac
            ;;

@HEALTHCHECK_BASH@
        server)
            case "$prev" in
                --signal)
                    # Numeric value - no completion
                    ;;
                --profile)
                    _filedir
                    return 0
                    ;;
                *)
                    if [[ "$cur" == -* ]]; then
                        COMPREPLY=($(compgen -W "-v --verbose -d --debug -s --signal -1 --once -p --pdb -P --passive -m --memory --profile -h --help" -- "$cur"))
                    else
                        # Complete .conf files
                        for dir in . $config_dirs; do
                            if [[ -d "$dir" ]]; then
                                COMPREPLY+=($(compgen -W "$(find "$dir" -maxdepth 1 -name "*.conf" -exec basename {} \\; 2>/dev/null)" -- "$cur"))
                            fi
                        done
                        _filedir conf
                    fi
                    ;;
            esac
            ;;

        env)
            COMPREPLY=($(compgen -W "-d --diff -e --env -h --help" -- "$cur"))
            ;;

        configuration)
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=($(compgen -W "validate export syntax example" -- "$cur"))
                return 0
            fi
            case "${words[2]}" in
                validate|export)
                    if [[ "$cur" == -* ]]; then
                        local opts="-n --neighbor -r --route -v --verbose -p --pdb -h --help"
                        [[ "${words[2]}" == export ]] && opts="-o --output -i --indent -p --pdb -h --help"
                        COMPREPLY=($(compgen -W "$opts" -- "$cur"))
                    else
                        # Complete .conf files
                        for dir in . $config_dirs; do
                            if [[ -d "$dir" ]]; then
                                COMPREPLY+=($(compgen -W "$(find "$dir" -maxdepth 1 -name "*.conf" -exec basename {} \\; 2>/dev/null)" -- "$cur"))
                            fi
                        done
                        _filedir conf
                    fi
                    ;;
                syntax)
                    COMPREPLY=($(compgen -W "--json --yang -h --help" -- "$cur"))
                    ;;
                example)
                    COMPREPLY=($(compgen -W "neighbor full -h --help" -- "$cur"))
                    ;;
            esac
            ;;

        migrate)
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=($(compgen -W "conf api" -- "$cur"))
                return 0
            fi
            case "${words[2]}" in
                conf)
                    if [[ "$cur" == -* ]]; then
                        COMPREPLY=($(compgen -W "-f --from -t --to -o --output -i --inplace -n --dry-run -v --verbose -w --wrap-api -h --help" -- "$cur"))
                    else
                        _filedir conf
                    fi
                    ;;
                api)
                    COMPREPLY=($(compgen -W "-f --from -t --to -v --verbose -e --exec -h --help" -- "$cur"))
                    ;;
            esac
            ;;

        schema)
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=($(compgen -W "export --compact -h --help" -- "$cur"))
            else
                COMPREPLY=($(compgen -W "--compact -h --help" -- "$cur"))
            fi
            ;;

        decode)
            case "$prev" in
                -c|--configuration)
                    for dir in . $config_dirs; do
                        if [[ -d "$dir" ]]; then
                            COMPREPLY+=($(compgen -W "$(find "$dir" -maxdepth 1 -name "*.conf" -exec basename {} \\; 2>/dev/null)" -- "$cur"))
                        fi
                    done
                    _filedir conf
                    return 0
                    ;;
                -f|--family)
                    local families=(
                        "ipv4 unicast" "ipv4 multicast" "ipv4 mpls-vpn" "ipv4 flow"
                        "ipv6 unicast" "ipv6 mpls-vpn" "ipv6 flow"
                        "l2vpn vpls" "l2vpn evpn"
                        "bgp-ls bgp-ls" "bgp-ls bgp-ls-vpn"
                    )
                    # Quote families with spaces
                    COMPREPLY=($(compgen -W "$(printf '"%s" ' "${families[@]}")" -- "$cur"))
                    return 0
                    ;;
                *)
                    if [[ "$cur" == -* ]]; then
                        COMPREPLY=($(compgen -W "-n --nlri -u --update -o --open -d --debug -p --pdb -c --configuration -f --family -i --path-information -h --help" -- "$cur"))
                    fi
                    # Otherwise, user is entering hex payload - no completion
                    ;;
            esac
            ;;

        encode)
            case "$prev" in
                -c|--configuration)
                    for dir in . $config_dirs; do
                        if [[ -d "$dir" ]]; then
                            COMPREPLY+=($(compgen -W "$(find "$dir" -maxdepth 1 -name "*.conf" -exec basename {} \\; 2>/dev/null)" -- "$cur"))
                        fi
                    done
                    _filedir conf
                    return 0
                    ;;
                -f|--family)
                    local families=(
                        "ipv4 unicast" "ipv4 multicast" "ipv4 mpls-vpn" "ipv4 flow"
                        "ipv6 unicast" "ipv6 mpls-vpn" "ipv6 flow"
                        "l2vpn vpls" "l2vpn evpn"
                        "bgp-ls bgp-ls" "bgp-ls bgp-ls-vpn"
                    )
                    COMPREPLY=($(compgen -W "$(printf '"%s" ' "${families[@]}")" -- "$cur"))
                    return 0
                    ;;
                -a|--local-as|-z|--peer-as)
                    # AS numbers - no completion
                    ;;
                *)
                    if [[ "$cur" == -* ]]; then
                        COMPREPLY=($(compgen -W "-f --family -a --local-as -z --peer-as -i --path-information -n --nlri-only --no-header -c --configuration -d --debug -p --pdb -h --help" -- "$cur"))
                    fi
                    # Otherwise, user is entering route config - no completion
                    ;;
            esac
            ;;

        shell)
            # After 'shell', suggest subcommands
            if [[ $cword -eq 2 ]]; then
                COMPREPLY=($(compgen -W "install uninstall completion" -- "$cur"))
            elif [[ $cword -eq 3 ]]; then
                # After 'shell install/uninstall/completion', suggest shells
                COMPREPLY=($(compgen -W "bash zsh fish exabgpcli" -- "$cur"))
            fi
            ;;
    esac
}

complete -F _exabgp exabgp
""".replace('@HEALTHCHECK_BASH@', _healthcheck_bash())


def generate_zsh_completion() -> str:
    """Generate Zsh completion script."""
    return """#compdef exabgp
# Zsh completion for exabgp
# Copyright (c) 2009-2025 Exa Networks. All rights reserved.
# License: 3-clause BSD.

_exabgp() {
    local context state state_descr line
    typeset -A opt_args

    local config_dirs=(. etc/exabgp /etc/exabgp)
    local -a config_files
    for dir in $config_dirs; do
        if [[ -d "$dir" ]]; then
            config_files+=(${dir}/*.conf(N:t))
        fi
    done

    local -a subcommands
    subcommands=(
        'version:Report ExaBGP version'
        'cli:Interactive CLI with tab completion'
        'run:Execute single command non-interactively'
        'healthcheck:Monitor services and announce/withdraw routes'
        'server:Start ExaBGP daemon'
        'env:Show ExaBGP configuration information'
        'configuration:Validate, export or describe a configuration'
        'migrate:Migrate configuration or API commands between versions'
        'schema:Export the configuration schema'
        'decode:Decode hex-encoded BGP packets'
        'encode:Encode route config to BGP packets'
        'shell:Manage shell completion'
    )

    # Check if first argument is a subcommand
    if (( CURRENT == 2 )); then
        # First argument: complete subcommands or .conf files (backward compat)
        _alternative \\
            'subcommands:subcommand:((${subcommands}))' \\
            'configs:configuration file:compadd ${config_files}' \\
            'files:configuration file:_files -g "*.conf"'
        return 0
    fi

    local subcommand="${words[2]}"

    # If not a known subcommand, treat as 'server' (4.x compatibility)
    if [[ ! " version cli run healthcheck server env configuration migrate schema decode encode shell " =~ " $subcommand " ]]; then
        subcommand="server"
    fi

    case "$subcommand" in
        version)
            # No arguments for version
            ;;

        cli)
            _arguments \\
                '(- *)'{-h,--help}'[Show help message]' \\
                '--pipename[Name of the pipe]:pipe name' \\
                '--no-color[Disable colored output]'
            ;;

        run)
            _arguments \\
                '(- *)'{-h,--help}'[Show help message]' \\
                '--pipename[Name of the pipe]:pipe name' \\
                '--pipe[Use named pipe transport]' \\
                '--socket[Use Unix socket transport (default)]' \\
                '--batch[Execute commands from file]:file:_files' \\
                '--no-color[Disable colored output]' \\
                '*:command:'
            ;;

@HEALTHCHECK_ZSH@
        server)
            _arguments \\
                '(- *)'{-h,--help}'[Show help message]' \\
                '(-v --verbose)'{-v,--verbose}'[Toggle all logging]' \\
                '(-d --debug)'{-d,--debug}'[Start Python debugger on issue]' \\
                '(-s --signal)'{-s,--signal}'[Issue SIGUSR1 after N seconds]:seconds' \\
                '(-1 --once)'{-1,--once}'[Only one connection attempt]' \\
                '(-p --pdb)'{-p,--pdb}'[Fire debugger on critical logging]' \\
                '(-P --passive)'{-P,--passive}'[Only accept incoming connections]' \\
                '(-m --memory)'{-m,--memory}'[Display memory usage on exit]' \\
                '--profile[Enable profiling]:file:_files' \\
                '*:configuration file:_alternative "configs:configuration file:compadd ${config_files}" "files:configuration file:_files -g \\"*.conf\\""'
            ;;

        env)
            _arguments \\
                '(- *)'{-h,--help}'[Show help message]' \\
                '(-d --diff)'{-d,--diff}'[Show only differences from defaults]' \\
                '(-e --env)'{-e,--env}'[Display using environment format]'
            ;;

        configuration)
            if (( CURRENT == 3 )); then
                _values 'configuration command' \\
                    'validate[Validate configuration files]' \\
                    'export[Export the parsed configuration as JSON]' \\
                    'syntax[Show what the configuration accepts]' \\
                    'example[Generate a documented configuration example]'
                return 0
            fi
            shift 2 words
            (( CURRENT -= 2 ))
            case "${words[1]}" in
                validate)
                    _arguments \\
                        '(- *)'{-h,--help}'[Show help message]' \\
                        '(-n --neighbor)'{-n,--neighbor}'[Check parsing of neighbors]' \\
                        '(-r --route)'{-r,--route}'[Check parsing of routes]' \\
                        '(-v --verbose)'{-v,--verbose}'[Be verbose in display]' \\
                        '(-p --pdb)'{-p,--pdb}'[Fire debugger on critical logging]' \\
                        '*:configuration file:_alternative "configs:configuration file:compadd ${config_files}" "files:configuration file:_files -g \\"*.conf\\""'
                    ;;
                export)
                    _arguments \\
                        '(- *)'{-h,--help}'[Show help message]' \\
                        '(-o --output)'{-o,--output}'[Output file]:file:_files' \\
                        '(-i --indent)'{-i,--indent}'[JSON indentation]:spaces' \\
                        '(-p --pdb)'{-p,--pdb}'[Fire debugger on critical logging]' \\
                        ':configuration file:_alternative "configs:configuration file:compadd ${config_files}" "files:configuration file:_files -g \\"*.conf\\""'
                    ;;
                syntax)
                    _arguments \\
                        '(- *)'{-h,--help}'[Show help message]' \\
                        '(--yang)--json[Print the JSON Schema of the values]' \\
                        '(--json)--yang[Print the YANG module of the values]' \\
                        '*:section:'
                    ;;
                example)
                    _arguments \\
                        '(- *)'{-h,--help}'[Show help message]' \\
                        ':kind:(neighbor full)'
                    ;;
            esac
            ;;

        migrate)
            if (( CURRENT == 3 )); then
                _values 'migrate command' \\
                    'conf[Migrate a configuration file]' \\
                    'api[Migrate API commands]'
                return 0
            fi
            shift 2 words
            (( CURRENT -= 2 ))
            case "${words[1]}" in
                conf)
                    _arguments \\
                        '(- *)'{-h,--help}'[Show help message]' \\
                        '(-f --from)'{-f,--from}'[Source version]:version:(3.4 4 5)' \\
                        '(-t --to)'{-t,--to}'[Target version]:version:(4 5 main)' \\
                        '(-o --output)'{-o,--output}'[Output file]:file:_files' \\
                        '(-i --inplace)'{-i,--inplace}'[Modify the file in place]' \\
                        '(-n --dry-run)'{-n,--dry-run}'[Show changes without applying]' \\
                        '(-v --verbose)'{-v,--verbose}'[Show each transformation]' \\
                        '(-w --wrap-api)'{-w,--wrap-api}'[Wrap run commands with the API bridge]' \\
                        ':configuration file:_files -g "*.conf"'
                    ;;
                api)
                    _arguments \\
                        '(- *)'{-h,--help}'[Show help message]' \\
                        '(-f --from)'{-f,--from}'[Source API version]:version:(4 5)' \\
                        '(-t --to)'{-t,--to}'[Target API version]:version:(5 main)' \\
                        '(-v --verbose)'{-v,--verbose}'[Show each transformation]' \\
                        '(-e --exec)'{-e,--exec}'[Run a program and translate its commands]:command:_command_names'
                    ;;
            esac
            ;;

        schema)
            _arguments \\
                '(- *)'{-h,--help}'[Show help message]' \\
                '--compact[Output minified JSON]' \\
                '1:action:(export)' \\
                '2:section:'
            ;;

        decode)
            local -a families
            families=(
                'ipv4\\ unicast:IPv4 unicast'
                'ipv4\\ multicast:IPv4 multicast'
                'ipv4\\ mpls-vpn:IPv4 MPLS VPN'
                'ipv4\\ flow:IPv4 FlowSpec'
                'ipv6\\ unicast:IPv6 unicast'
                'ipv6\\ mpls-vpn:IPv6 MPLS VPN'
                'ipv6\\ flow:IPv6 FlowSpec'
                'l2vpn\\ vpls:L2VPN VPLS'
                'l2vpn\\ evpn:L2VPN EVPN'
                'bgp-ls\\ bgp-ls:BGP Link State'
            )

            _arguments \\
                '(- *)'{-h,--help}'[Show help message]' \\
                '(-n --nlri)'{-n,--nlri}'[Data is only the NLRI]' \\
                '(-u --update)'{-u,--update}'[Data is an update message]' \\
                '(-o --open)'{-o,--open}'[Data is an open message]' \\
                '(-d --debug)'{-d,--debug}'[Start Python debugger on errors]' \\
                '(-p --pdb)'{-p,--pdb}'[Fire debugger on fault]' \\
                '(-c --configuration)'{-c,--configuration}'[Configuration file]:file:_alternative "configs:configuration file:compadd ${config_files}" "files:configuration file:_files -g \\"*.conf\\""' \\
                '(-f --family)'{-f,--family}'[Address family]:family:compadd -d families ${families%%:*}' \\
                '(-i --path-information)'{-i,--path-information}'[Decode path-information]' \\
                ':hex payload:'
            ;;

        encode)
            local -a families
            families=(
                'ipv4\\ unicast:IPv4 unicast'
                'ipv4\\ multicast:IPv4 multicast'
                'ipv4\\ mpls-vpn:IPv4 MPLS VPN'
                'ipv4\\ flow:IPv4 FlowSpec'
                'ipv6\\ unicast:IPv6 unicast'
                'ipv6\\ mpls-vpn:IPv6 MPLS VPN'
                'ipv6\\ flow:IPv6 FlowSpec'
                'l2vpn\\ vpls:L2VPN VPLS'
                'l2vpn\\ evpn:L2VPN EVPN'
                'bgp-ls\\ bgp-ls:BGP Link State'
            )

            _arguments \\
                '(- *)'{-h,--help}'[Show help message]' \\
                '(-f --family)'{-f,--family}'[Address family]:family:compadd -d families ${families%%:*}' \\
                '(-a --local-as)'{-a,--local-as}'[Local AS number]:as number' \\
                '(-z --peer-as)'{-z,--peer-as}'[Peer AS number]:as number' \\
                '(-i --path-information)'{-i,--path-information}'[Enable add-path]' \\
                '(-n --nlri-only)'{-n,--nlri-only}'[Output only NLRI bytes]' \\
                '--no-header[Exclude BGP 19-byte header]' \\
                '(-c --configuration)'{-c,--configuration}'[Configuration file]:file:_alternative "configs:configuration file:compadd ${config_files}" "files:configuration file:_files -g \\"*.conf\\""' \\
                '(-d --debug)'{-d,--debug}'[Enable debug logging]' \\
                '(-p --pdb)'{-p,--pdb}'[Enable debugger on error]' \\
                ':route config:'
            ;;

        shell)
            local -a shell_cmds
            shell_cmds=(
                'install:Install shell completion'
                'uninstall:Uninstall shell completion'
                'completion:Generate completion script'
            )

            _arguments \\
                '1:command:((${shell_cmds}))' \\
                '2:shell:(bash zsh fish exabgpcli)'
            ;;
    esac
}

_exabgp "$@"
""".replace('@HEALTHCHECK_ZSH@', _healthcheck_zsh())


def generate_fish_completion() -> str:
    """Generate Fish completion script."""
    return """# Fish completion for exabgp
# Copyright (c) 2009-2025 Exa Networks. All rights reserved.
# License: 3-clause BSD.

# Helper function to check if a subcommand has been given
function __fish_exabgp_using_subcommand
    set -l cmd (commandline -opc)
    set -l subcommands version cli run healthcheck server env configuration migrate schema decode encode shell

    if set -q cmd[2]
        if contains -- $cmd[2] $subcommands
            return 0
        end
    end
    return 1
end

# Helper function to get current subcommand
function __fish_exabgp_subcommand
    set -l cmd (commandline -opc)
    if set -q cmd[2]
        echo $cmd[2]
    end
end

# Helper function to find .conf files
function __fish_exabgp_conf_files
    set -l config_dirs . etc/exabgp /etc/exabgp
    for dir in $config_dirs
        if test -d $dir
            find $dir -maxdepth 1 -name "*.conf" 2>/dev/null | string replace -r '.*/' ''
        end
    end
end

# Subcommands (only suggest if no subcommand given yet)
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'version' -d 'Report ExaBGP version'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'cli' -d 'Interactive CLI with tab completion'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'run' -d 'Execute single command non-interactively'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'healthcheck' -d 'Monitor services and announce/withdraw routes'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'server' -d 'Start ExaBGP daemon'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'env' -d 'Show ExaBGP configuration information'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'configuration' -d 'Validate, export or describe a configuration'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'migrate' -d 'Migrate configuration or API commands between versions'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'schema' -d 'Export the configuration schema'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'decode' -d 'Decode hex-encoded BGP packets'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'encode' -d 'Encode route config to BGP packets'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a 'shell' -d 'Manage shell completion'

# No file names unless asked for: fish offers them for every argument otherwise, beside the
# subcommands and choices which belong there
complete -c exabgp -f

# Backward compatibility: suggest .conf files as first argument
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -a '(__fish_exabgp_conf_files)'
complete -c exabgp -n 'not __fish_exabgp_using_subcommand' -F

# Common option
complete -c exabgp -s h -l help -d 'Show help message'

# cli subcommand
complete -c exabgp -n '__fish_seen_subcommand_from cli' -l pipename -d 'Name of the pipe' -r
complete -c exabgp -n '__fish_seen_subcommand_from cli' -l no-color -d 'Disable colored output'

# run subcommand
complete -c exabgp -n '__fish_seen_subcommand_from run' -l pipename -d 'Name of the pipe' -r
complete -c exabgp -n '__fish_seen_subcommand_from run' -l pipe -d 'Use named pipe transport'
complete -c exabgp -n '__fish_seen_subcommand_from run' -l socket -d 'Use Unix socket transport (default)'
complete -c exabgp -n '__fish_seen_subcommand_from run' -l batch -d 'Execute commands from file' -r -F
complete -c exabgp -n '__fish_seen_subcommand_from run' -l no-color -d 'Disable colored output'

@HEALTHCHECK_FISH@
# server subcommand
complete -c exabgp -n '__fish_seen_subcommand_from server' -s v -l verbose -d 'Toggle all logging'
complete -c exabgp -n '__fish_seen_subcommand_from server' -s d -l debug -d 'Start Python debugger on issue'
complete -c exabgp -n '__fish_seen_subcommand_from server' -s s -l signal -d 'Issue SIGUSR1 after N seconds' -r
complete -c exabgp -n '__fish_seen_subcommand_from server' -s 1 -l once -d 'Only one connection attempt'
complete -c exabgp -n '__fish_seen_subcommand_from server' -s p -l pdb -d 'Fire debugger on critical logging'
complete -c exabgp -n '__fish_seen_subcommand_from server' -s P -l passive -d 'Only accept incoming connections'
complete -c exabgp -n '__fish_seen_subcommand_from server' -s m -l memory -d 'Display memory usage on exit'
complete -c exabgp -n '__fish_seen_subcommand_from server' -l profile -d 'Enable profiling' -r -F
complete -c exabgp -n '__fish_seen_subcommand_from server' -a '(__fish_exabgp_conf_files)'
complete -c exabgp -n '__fish_seen_subcommand_from server' -F

# env subcommand
complete -c exabgp -n '__fish_seen_subcommand_from env' -s d -l diff -d 'Show only differences from defaults'
complete -c exabgp -n '__fish_seen_subcommand_from env' -s e -l env -d 'Display using environment format'

# configuration subcommand
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and not __fish_seen_subcommand_from validate export syntax example' -a 'validate' -d 'Validate configuration files'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and not __fish_seen_subcommand_from validate export syntax example' -a 'export' -d 'Export the parsed configuration as JSON'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and not __fish_seen_subcommand_from validate export syntax example' -a 'syntax' -d 'Show what the configuration accepts'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and not __fish_seen_subcommand_from validate export syntax example' -a 'example' -d 'Generate a documented configuration example'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from validate' -s n -l neighbor -d 'Check parsing of neighbors'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from validate' -s r -l route -d 'Check parsing of routes'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from validate' -s v -l verbose -d 'Be verbose in display'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from validate export' -s p -l pdb -d 'Fire debugger on critical logging'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from validate export' -a '(__fish_exabgp_conf_files)'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from validate export' -F
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from export' -s o -l output -d 'Output file' -r -F
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from export' -s i -l indent -d 'JSON indentation' -r
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from syntax' -l json -d 'Print the JSON Schema of the values'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from syntax' -l yang -d 'Print the YANG module of the values'
complete -c exabgp -n '__fish_seen_subcommand_from configuration; and __fish_seen_subcommand_from example' -a 'neighbor full'

# migrate subcommand
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and not __fish_seen_subcommand_from conf api' -a 'conf' -d 'Migrate a configuration file'
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and not __fish_seen_subcommand_from conf api' -a 'api' -d 'Migrate API commands'
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from conf' -F
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from conf' -s f -l from -d 'Source version' -r -a '3.4 4 5'
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from conf' -s t -l to -d 'Target version' -r -a '4 5 main'
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from conf' -s o -l output -d 'Output file' -r -F
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from conf' -s i -l inplace -d 'Modify the file in place'
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from conf' -s n -l dry-run -d 'Show changes without applying'
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from conf' -s w -l wrap-api -d 'Wrap run commands with the API bridge'
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from api' -s f -l from -d 'Source API version' -r -a '4 5'
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from api' -s t -l to -d 'Target API version' -r -a '5 main'
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from api' -s e -l exec -d 'Run a program and translate its commands' -r
complete -c exabgp -n '__fish_seen_subcommand_from migrate; and __fish_seen_subcommand_from conf api' -s v -l verbose -d 'Show each transformation'

# schema subcommand
complete -c exabgp -n '__fish_seen_subcommand_from schema; and not __fish_seen_subcommand_from export' -a 'export' -d 'Export the configuration schema'
complete -c exabgp -n '__fish_seen_subcommand_from schema' -l compact -d 'Output minified JSON'

# decode subcommand
complete -c exabgp -n '__fish_seen_subcommand_from decode' -s n -l nlri -d 'Data is only the NLRI'
complete -c exabgp -n '__fish_seen_subcommand_from decode' -s u -l update -d 'Data is an update message'
complete -c exabgp -n '__fish_seen_subcommand_from decode' -s o -l open -d 'Data is an open message'
complete -c exabgp -n '__fish_seen_subcommand_from decode' -s d -l debug -d 'Start Python debugger on errors'
complete -c exabgp -n '__fish_seen_subcommand_from decode' -s p -l pdb -d 'Fire debugger on fault'
complete -c exabgp -n '__fish_seen_subcommand_from decode' -s c -l configuration -d 'Configuration file' -r -a '(__fish_exabgp_conf_files)'
complete -c exabgp -n '__fish_seen_subcommand_from decode' -s f -l family -d 'Address family' -r -a 'ipv4\\ unicast ipv4\\ multicast ipv4\\ mpls-vpn ipv4\\ flow ipv6\\ unicast ipv6\\ mpls-vpn ipv6\\ flow l2vpn\\ vpls l2vpn\\ evpn bgp-ls\\ bgp-ls'
complete -c exabgp -n '__fish_seen_subcommand_from decode' -s i -l path-information -d 'Decode path-information'

# encode subcommand
complete -c exabgp -n '__fish_seen_subcommand_from encode' -s f -l family -d 'Address family' -r -a 'ipv4\\ unicast ipv4\\ multicast ipv4\\ mpls-vpn ipv4\\ flow ipv6\\ unicast ipv6\\ mpls-vpn ipv6\\ flow l2vpn\\ vpls l2vpn\\ evpn bgp-ls\\ bgp-ls'
complete -c exabgp -n '__fish_seen_subcommand_from encode' -s a -l local-as -d 'Local AS number' -r
complete -c exabgp -n '__fish_seen_subcommand_from encode' -s z -l peer-as -d 'Peer AS number' -r
complete -c exabgp -n '__fish_seen_subcommand_from encode' -s i -l path-information -d 'Enable add-path'
complete -c exabgp -n '__fish_seen_subcommand_from encode' -s n -l nlri-only -d 'Output only NLRI bytes'
complete -c exabgp -n '__fish_seen_subcommand_from encode' -l no-header -d 'Exclude BGP 19-byte header'
complete -c exabgp -n '__fish_seen_subcommand_from encode' -s c -l configuration -d 'Configuration file' -r -a '(__fish_exabgp_conf_files)'
complete -c exabgp -n '__fish_seen_subcommand_from encode' -s d -l debug -d 'Enable debug logging'
complete -c exabgp -n '__fish_seen_subcommand_from encode' -s p -l pdb -d 'Enable debugger on error'

# shell subcommand
complete -c exabgp -n '__fish_seen_subcommand_from shell' -a 'install' -d 'Install shell completion'
complete -c exabgp -n '__fish_seen_subcommand_from shell' -a 'uninstall' -d 'Uninstall shell completion'
complete -c exabgp -n '__fish_seen_subcommand_from shell' -a 'completion' -d 'Generate completion script'

# After 'shell install/uninstall/completion', suggest shells
complete -c exabgp -n '__fish_seen_subcommand_from shell; and __fish_seen_subcommand_from install uninstall completion' -a 'bash zsh fish'
complete -c exabgp -n '__fish_seen_subcommand_from shell; and __fish_seen_subcommand_from install uninstall' -a 'exabgpcli' -d 'The deprecated 4.2 command'
""".replace('@HEALTHCHECK_FISH@', _healthcheck_fish())


def generate_completion(shell: str) -> str:
    """Generate completion script for the specified shell."""
    generators = {
        'bash': generate_bash_completion,
        'zsh': generate_zsh_completion,
        'fish': generate_fish_completion,
    }

    generator = generators.get(shell)
    if not generator:
        raise ValueError(f'Unknown shell: {shell}')

    return generator()


def completion_command(shell: str) -> int:
    """Output completion script to stdout."""
    if shell not in ('bash', 'zsh', 'fish'):
        sys.stderr.write(f"Error: Unknown shell '{shell}'. Supported: bash, zsh, fish\n")
        return 1

    try:
        script = generate_completion(shell)
        sys.stdout.write(script)
        return 0
    except ValueError as e:
        sys.stderr.write(f'Error generating completion: {e}\n')
        return 1


def install_completion(shell: str) -> int:
    """Install shell completion for the specified shell."""
    dest_path = get_completion_dest(shell)

    # Generate the completion script
    try:
        script = generate_completion(shell)
    except ValueError as e:
        sys.stderr.write(f'Error generating completion: {e}\n')
        return 1

    # Create destination directory if it doesn't exist
    dest_path.parent.mkdir(parents=True, exist_ok=True)

    # Write the file
    try:
        dest_path.write_text(script)
        sys.stdout.write(f'✓ Installed {shell} completion to: {dest_path}\n')
    except OSError as e:
        sys.stderr.write(f'Error installing completion: {e}\n')
        return 1

    # Print activation instructions
    activation = get_activation_message(shell)
    sys.stdout.write(f'\nTo activate completion, {activation}\n')

    # Verify completion works
    sys.stdout.write('\nVerify by running: exabgp <TAB>\n')
    sys.stdout.write(f'You should see: {"  ".join(sorted(SUBCOMMANDS))}\n')

    return 0


def uninstall_completion(shell: str) -> int:
    """Uninstall shell completion for the specified shell."""
    dest_path = get_completion_dest(shell)

    if not dest_path.exists():
        sys.stdout.write(f'✓ {shell.capitalize()} completion is not installed at: {dest_path}\n')
        return 0

    # Remove the file
    try:
        dest_path.unlink()
        sys.stdout.write(f'✓ Removed {shell} completion from: {dest_path}\n')

        # Check if parent directory is now empty and remove it
        if dest_path.parent.exists() and not any(dest_path.parent.iterdir()):
            dest_path.parent.rmdir()
            sys.stdout.write(f'✓ Removed empty directory: {dest_path.parent}\n')

    except OSError as e:
        sys.stderr.write(f'Error removing completion: {e}\n')
        return 1

    sys.stdout.write('\nCompletion removed. Restart your shell for changes to take effect.\n')
    return 0


def cmdline(args: argparse.Namespace) -> int:
    """Handle 'exabgp shell' subcommands."""
    if not hasattr(args, 'shell_command') or args.shell_command is None:
        sys.stderr.write('Error: Please specify a subcommand (install, uninstall, or completion)\n')
        sys.stderr.write('Usage: exabgp shell install [bash|zsh|fish]\n')
        sys.stderr.write('       exabgp shell uninstall [bash|zsh|fish]\n')
        sys.stderr.write('       exabgp shell completion <bash|zsh|fish>\n')
        sys.stderr.write('       exabgp shell install|uninstall exabgpcli [--directory DIR]\n')
        return 1

    if args.shell == exabgpcli.NAME:
        if args.shell_command == 'install':
            return exabgpcli.install(args.directory)
        return exabgpcli.uninstall(args.directory)

    if getattr(args, 'directory', None) is not None:
        sys.stderr.write(f'Error: --directory is for {exabgpcli.NAME}, a completion has its own place\n')
        return 1

    shell = args.shell if hasattr(args, 'shell') and args.shell else detect_shell()

    if shell not in ('bash', 'zsh', 'fish'):
        sys.stderr.write(f"Error: Unknown shell '{shell}'. Supported: bash, zsh, fish\n")
        return 1

    if args.shell_command == 'install':
        return install_completion(shell)
    elif args.shell_command == 'uninstall':
        return uninstall_completion(shell)
    elif args.shell_command == 'completion':
        # For 'completion' command, shell argument is required
        if not hasattr(args, 'shell') or not args.shell:
            sys.stderr.write('Error: Shell argument required for completion command\n')
            sys.stderr.write('Usage: exabgp shell completion <bash|zsh|fish>\n')
            return 1
        return completion_command(args.shell)
    else:
        sys.stderr.write(f"Error: Unknown command '{args.shell_command}'\n")
        return 1


def setargs(parser: argparse.ArgumentParser) -> None:
    """Configure argparse subcommand for 'shell' commands."""
    subparsers = parser.add_subparsers(dest='shell_command', help='Shell completion commands')

    # 'shell install' subcommand
    install_parser = subparsers.add_parser(
        'install', help='Install shell completion scripts', description='Install shell completion for the current shell'
    )
    install_parser.add_argument(
        'shell',
        nargs='?',
        choices=['bash', 'zsh', 'fish', exabgpcli.NAME],
        help='Shell to install completion for (auto-detects if not specified), or the deprecated 4.2 command',
    )
    install_parser.add_argument('--directory', metavar='DIR', help='Where exabgpcli is, if not next to exabgp')

    # 'shell uninstall' subcommand
    uninstall_parser = subparsers.add_parser(
        'uninstall',
        help='Uninstall shell completion scripts',
        description='Uninstall shell completion for the current shell',
    )
    uninstall_parser.add_argument(
        'shell',
        nargs='?',
        choices=['bash', 'zsh', 'fish', exabgpcli.NAME],
        help='Shell to uninstall completion for (auto-detects if not specified), or the deprecated 4.2 command',
    )
    uninstall_parser.add_argument('--directory', metavar='DIR', help='Where exabgpcli is, if not next to exabgp')

    # 'shell completion' subcommand - outputs to stdout
    completion_parser = subparsers.add_parser(
        'completion', help='Generate completion script', description='Output completion script to stdout'
    )
    completion_parser.add_argument(
        'shell', choices=['bash', 'zsh', 'fish'], help='Shell to generate completion for (required)'
    )
