"""Load Anchor IDL files and decode instruction data and events."""

import base64
import json
import struct
from typing import Any

import base58

# Constants for Anchor data layout
DISCRIMINATOR_SIZE = 8
PUBLIC_KEY_SIZE = 32
STRING_LENGTH_PREFIX_SIZE = 4
VEC_LENGTH_PREFIX_SIZE = 4
ENUM_DISCRIMINATOR_SIZE = 1
OPTION_PREFIX_SIZE = 1


class IDLParser:
    """Parser for automatically decoding instructions and events using IDL definitions."""

    # A single source of truth for primitive type information, mapping the type name
    # to its struct format character and size in bytes.
    _PRIMITIVE_TYPE_INFO = {
        # type_name: (format_char, size_in_bytes)
        "u8": ("<B", 1),
        "u16": ("<H", 2),
        "u32": ("<I", 4),
        "u64": ("<Q", 8),
        "i8": ("<b", 1),
        "i16": ("<h", 2),
        "i32": ("<i", 4),
        "i64": ("<q", 8),
        "bool": ("<?", 1),
        "pubkey": (None, PUBLIC_KEY_SIZE),
        "string": (
            None,
            STRING_LENGTH_PREFIX_SIZE,
        ),  # Min size is for the length prefix
    }

    def __init__(self, idl_path: str, verbose: bool = False):
        """Initialize the IDL parser.

        Args:
            idl_path: Path to the IDL JSON file
            verbose: Whether to print debug information during initialization
        """
        self.verbose = verbose
        with open(idl_path) as f:
            self.idl = json.load(f)
        self.instructions: dict[bytes, dict[str, Any]] = {}
        self.events: dict[bytes, dict[str, Any]] = {}
        self.types: dict[str, dict[str, Any]] = {}
        self.instruction_min_sizes: dict[bytes, int] = {}
        self._build_instruction_map()
        self._build_event_map()
        self._build_type_map()
        self._calculate_instruction_sizes()

    # --------------------------------------------------------------------------
    # Public Methods (External API) - Instructions
    # --------------------------------------------------------------------------

    def get_instruction_discriminators(self) -> dict[str, bytes]:
        """Get a mapping of instruction names to their discriminators."""
        return {instr["name"]: disc for disc, instr in self.instructions.items()}

    def get_instruction_names(self) -> list[str]:
        """Get a list of all available instruction names."""
        return [instr["name"] for instr in self.instructions.values()]

    def validate_instruction_data_length(
        self, ix_data: bytes, discriminator: bytes
    ) -> bool:
        """Validate that instruction data meets minimum length requirements."""
        if discriminator not in self.instruction_min_sizes:
            return True  # Allow if we don't know the expected size

        expected_min_size = self.instruction_min_sizes[discriminator]
        actual_size = len(ix_data)

        if actual_size < expected_min_size:
            instruction_name = self.instructions[discriminator]["name"]
            if self.verbose:
                print(
                    f"⚠️  Instruction data for '{instruction_name}' is shorter than the expected minimum "
                    f"({actual_size}/{expected_min_size} bytes)."
                )
            return False

        return True

    def decode_instruction(
        self, ix_data: bytes, keys: list[bytes], accounts: list[int]
    ) -> dict[str, Any] | None:
        """Decode instruction data using IDL definitions."""
        if len(ix_data) < DISCRIMINATOR_SIZE:
            return None

        discriminator = ix_data[:DISCRIMINATOR_SIZE]
        if discriminator not in self.instructions:
            return None

        if not self.validate_instruction_data_length(ix_data, discriminator):
            return None

        instruction = self.instructions[discriminator]
        data_args = ix_data[DISCRIMINATOR_SIZE:]

        args = self._decode_instruction_args(instruction, data_args)
        if args is None:
            return None

        # Helper to safely retrieve account public keys
        def get_account_key(index: int) -> str | None:
            if index < len(accounts):
                account_index = accounts[index]
                if account_index < len(keys):
                    return base58.b58encode(keys[account_index]).decode("utf-8")
            return None  # Return None for invalid indices

        # Build account info based on instruction definition
        account_info = {}
        instruction_accounts = instruction.get("accounts", [])
        for i, account_def in enumerate(instruction_accounts):
            account_info[account_def["name"]] = get_account_key(i)

        return {
            "instruction_name": instruction["name"],
            "args": args,
            "accounts": account_info,
        }

    def _decode_instruction_args(
        self, instruction: dict[str, Any], data_args: bytes
    ) -> dict[str, Any] | None:
        """Decode instruction arguments, or None if the data is malformed.

        Trailing option-typed args can legally be absent from the wire (e.g.
        create_v2's is_cashback_enabled): when the buffer is exhausted and every
        remaining arg is optional, they are reported as unset rather than
        failing the whole decode.
        """
        args: dict[str, Any] = {}
        decode_offset = 0
        arg_defs = instruction.get("args", [])
        for i, arg in enumerate(arg_defs):
            if decode_offset >= len(data_args) and all(
                self._is_optional_type(remaining["type"]) for remaining in arg_defs[i:]
            ):
                for remaining in arg_defs[i:]:
                    args[remaining["name"]] = None
                break
            try:
                value, decode_offset = self._decode_type(
                    data_args, decode_offset, arg["type"]
                )
                args[arg["name"]] = value
            except Exception as e:
                if self.verbose:
                    print(f"❌ Decode error in argument '{arg['name']}': {e}")
                return None
        return args

    # --------------------------------------------------------------------------
    # Public Methods (External API) - Events
    # --------------------------------------------------------------------------

    def get_event_discriminators(self) -> dict[str, bytes]:
        """Get a mapping of event names to their discriminators."""
        return {event["name"]: disc for disc, event in self.events.items()}

    def get_event_names(self) -> list[str]:
        """Get a list of all available event names."""
        return [event["name"] for event in self.events.values()]

    def decode_event_data(
        self, event_data: bytes, event_name: str | None = None
    ) -> dict[str, Any] | None:
        """Decode event data using IDL event definitions.

        Args:
            event_data: Raw event data bytes (typically from base64 decoded log data)
            event_name: Optional event name to decode as. If None, will try to match discriminator.

        Returns:
            Decoded event data as a dictionary, or None if decoding fails.
        """
        if len(event_data) < DISCRIMINATOR_SIZE:
            return None

        discriminator = event_data[:DISCRIMINATOR_SIZE]

        # Find event definition by discriminator in events section
        if discriminator not in self.events:
            if self.verbose:
                print(f"Unknown event discriminator: {discriminator.hex()}")
            return None

        event_def = self.events[discriminator]

        # If event_name provided, validate it matches
        if event_name and event_def["name"] != event_name:
            if self.verbose:
                print(
                    f"Event name mismatch: expected {event_name}, got {event_def['name']}"
                )
            return None

        # Get the actual structure definition from types section
        event_name_actual = event_def["name"]
        if event_name_actual not in self.types:
            if self.verbose:
                print(f"Event type {event_name_actual} not found in types section")
            return None

        type_def = self.types[event_name_actual]
        event_type = type_def.get("type", {})

        # Decode event fields
        try:
            event_fields = {}
            data_part = event_data[DISCRIMINATOR_SIZE:]
            decode_offset = 0

            if event_type.get("kind") != "struct":
                if self.verbose:
                    print(
                        f"Event {event_name_actual} is not a struct type: {event_type.get('kind', 'NO KIND')}"
                    )
                    print(f"Available keys in type_def: {list(type_def.keys())}")
                    print(f"Event type structure: {event_type}")
                return None

            # Decode each field in the struct
            fields = event_type.get("fields", [])
            if self.verbose:
                print(f"Decoding {len(fields)} fields for event {event_name_actual}")

            for field in fields:
                if self.verbose:
                    print(f"Decoding field: {field['name']} ({field['type']})")

                try:
                    value, decode_offset = self._decode_type(
                        data_part, decode_offset, field["type"]
                    )
                    event_fields[field["name"]] = value

                    if self.verbose:
                        if field["type"] == "string":
                            print(f"  -> '{value}'")
                        elif field["type"] == "pubkey":
                            print(f"  -> {value}")
                        else:
                            print(f"  -> {value}")

                except Exception as e:
                    if self.verbose:
                        print(f"Error decoding field {field['name']}: {e}")
                    # Every later field would be read from the wrong offset:
                    # keep the fields decoded so far and stop. An older,
                    # shorter event ends here too.
                    break

            return {"event_name": event_name_actual, "fields": event_fields}

        except Exception as e:
            if self.verbose:
                print(f"❌ Error decoding event {event_name_actual}: {e}")
            return None

    def find_event_in_logs(
        self, logs: list[str], target_event_name: str | None = None
    ) -> dict[str, Any] | None:
        """Find and decode event data from transaction logs.

        Args:
            logs: List of log strings from a transaction
            target_event_name: Optional specific event name to look for

        Returns:
            Decoded event data if found, None otherwise
        """
        for log in logs:
            if "Program data:" in log:
                try:
                    # Extract base64 encoded data
                    encoded_data = log.split("Program data: ")[1].strip()
                    decoded_data = base64.b64decode(encoded_data)

                    event_data = self.decode_event_data(decoded_data, target_event_name)
                    if event_data:
                        return event_data

                except Exception as e:
                    if self.verbose:
                        print(f"Failed to decode log data: {e}")
                    continue

        return None

    # --------------------------------------------------------------------------
    # Public Methods (External API) - Account Data
    # --------------------------------------------------------------------------

    def decode_account_data(
        self,
        account_data: bytes,
        account_type_name: str,
        skip_discriminator: bool = True,
        *,
        zero_fill_trailing: bool = False,
    ) -> dict[str, Any] | None:
        """Decode account data using a specific account type from the IDL.

        Args:
            account_data: Raw account data bytes.
            account_type_name: Name of the account type in the IDL (e.g., "MyAccount").
            skip_discriminator: Whether to skip the first 8 bytes, which Anchor uses as a
                                type discriminator for account data. Set to False if your
                                data does not have this prefix.
            zero_fill_trailing: Read fields past the end of the data as zero. For
                                accounts whose program appends fields and leaves
                                accounts written earlier shorter.

        Returns:
            Decoded account data as a dictionary, or None if decoding fails.
        """
        try:
            if account_type_name not in self.types:
                if self.verbose:
                    print(f"Account type '{account_type_name}' not found in IDL")
                return None

            data = account_data
            if skip_discriminator:
                if len(account_data) < DISCRIMINATOR_SIZE:
                    if self.verbose:
                        print(
                            f"Account data too short to contain a discriminator: {len(account_data)} bytes"
                        )
                    return None
                data = account_data[DISCRIMINATOR_SIZE:]
            if zero_fill_trailing:
                data = bytes(data).ljust(
                    self._calculate_defined_type_min_size(account_type_name), b"\0"
                )

            decoded_data, _ = self._decode_defined_type(data, 0, account_type_name)
            return decoded_data

        except Exception as e:
            if self.verbose:
                print(f"Error decoding account data for {account_type_name}: {e}")
            return None

    # --------------------------------------------------------------------------
    # Public Methods (External API) - Errors
    # --------------------------------------------------------------------------

    def describe_error_code(self, code: int) -> str | None:
        """Render an Anchor custom error code as "<code> <Name>: <msg>".

        Args:
            code: The Custom(N) value from meta.err.

        Returns:
            A human-readable description, or None if this IDL's error table
            has no such code.
        """
        for err in self.idl.get("errors", []):
            if err.get("code") == code:
                return f"{code} {err['name']}: {err.get('msg', '')}".rstrip(": ")
        return None

    # --------------------------------------------------------------------------
    # Internal Helper Methods
    # --------------------------------------------------------------------------

    def _build_instruction_map(self):
        """Build a map of discriminators to instruction definitions."""
        for instruction in self.idl.get("instructions", []):
            # The discriminator from the JSON IDL is a list of u8 integers.
            discriminator = bytes(instruction["discriminator"])
            self.instructions[discriminator] = instruction

    def _build_event_map(self):
        """Build a map of discriminators to event definitions."""
        for event in self.idl.get("events", []):
            # The discriminator from the JSON IDL is a list of u8 integers.
            discriminator = bytes(event["discriminator"])
            self.events[discriminator] = event
            if self.verbose:
                print(
                    f"📅 Loaded event: {event['name']} with discriminator {discriminator.hex()}"
                )

    def _build_type_map(self):
        """Build a map of type names to their definitions."""
        for type_def in self.idl.get("types", []):
            self.types[type_def["name"]] = type_def

    def _calculate_instruction_sizes(self):
        """Calculate minimum data sizes for each instruction."""
        for discriminator, instruction in self.instructions.items():
            try:
                required_args = list(instruction.get("args", []))
                # Trailing option-typed args may be omitted from the wire
                # entirely, so they contribute nothing to the minimum size.
                while required_args and self._is_optional_type(
                    required_args[-1]["type"]
                ):
                    required_args.pop()
                min_size = DISCRIMINATOR_SIZE
                for arg in required_args:
                    min_size += self._calculate_type_min_size(arg["type"])
                self.instruction_min_sizes[discriminator] = min_size
                if self.verbose and instruction["name"] == "initialize":
                    print(f"📏 Initialize instruction min size: {min_size} bytes")
            except Exception as e:
                if self.verbose:
                    print(f"⚠️  Could not calculate size for {instruction['name']}: {e}")
                self.instruction_min_sizes[discriminator] = DISCRIMINATOR_SIZE

    def _calculate_type_min_size(self, type_def: str | dict) -> int:
        """Calculate minimum size in bytes for a type definition."""
        if isinstance(type_def, str):
            return self._get_primitive_size(type_def)

        if isinstance(type_def, dict):
            if "defined" in type_def:
                type_name = self._get_defined_type_name(type_def)
                return self._calculate_defined_type_min_size(type_name)
            if "array" in type_def:
                element_type, array_length = type_def["array"]
                element_size = self._calculate_type_min_size(element_type)
                return element_size * array_length
            if "option" in type_def:
                # The None form is just the tag byte.
                return OPTION_PREFIX_SIZE

        raise ValueError(
            f"Invalid or unknown type definition for size calculation: {type_def}"
        )

    def _is_optional_type(self, type_def: str | dict) -> bool:
        """Whether a type may legally be absent when it trails instruction data.

        Covers Anchor's native ``option`` wrapper and pump.fun's ``Option*``
        defined types — ``OptionBool`` (is_cashback_enabled, is_holder_reward)
        and ``OptionU64`` (creator_fee_bps). All are observed omitted from the
        wire when trailing.
        """
        if not isinstance(type_def, dict):
            return False
        if "option" in type_def:
            return True
        if "defined" in type_def:
            return self._get_defined_type_name(type_def).startswith("Option")
        return False

    def _get_primitive_size(self, type_name: str) -> int:
        """Get size in bytes for primitive types from the central map."""
        info = self._PRIMITIVE_TYPE_INFO.get(type_name)
        return info[1] if info else 0

    def _get_defined_type_name(self, type_def: dict[str, Any]) -> str:
        """Extracts the type name from a 'defined' type, handling old and new IDL formats."""
        defined_value = type_def["defined"]
        # New format: {'defined': {'name': 'MyType'}}
        # Old format: {'defined': 'MyType'}
        return (
            defined_value["name"] if isinstance(defined_value, dict) else defined_value
        )

    def _calculate_defined_type_min_size(self, type_name: str) -> int:
        """Calculate minimum size for user-defined types (structs and enums)."""
        if type_name not in self.types:
            raise ValueError(f"Unknown defined type: {type_name}")

        type_def = self.types[type_name]["type"]

        if type_def["kind"] == "struct":
            total = 0
            for field in type_def["fields"]:
                # Handle both named fields (dicts) and tuple fields (strings/dicts)
                field_type = field["type"] if isinstance(field, dict) else field
                total += self._calculate_type_min_size(field_type)
            return total

        if type_def["kind"] == "enum":
            # The size of an enum is its discriminator plus the size of its LARGEST variant,
            # as the data layout must accommodate any possible variant.
            max_variant_size = 0
            for variant in type_def["variants"]:
                variant_size = 0
                for field in variant.get("fields", []):
                    # A field can be a type string/dict (tuple variant) or a dict with a 'type' key (struct variant)
                    field_type = field["type"] if isinstance(field, dict) else field
                    variant_size += self._calculate_type_min_size(field_type)
                max_variant_size = max(max_variant_size, variant_size)
            return ENUM_DISCRIMINATOR_SIZE + max_variant_size

        raise ValueError(
            f"Unsupported type kind for size calculation: {type_def['kind']}"
        )

    def _decode_type(
        self, data: bytes, offset: int, type_def: str | dict
    ) -> tuple[Any, int]:
        """Decode a value based on its type definition."""
        if isinstance(type_def, str):
            return self._decode_primitive(data, offset, type_def)

        if isinstance(type_def, dict):
            if "defined" in type_def:
                type_name = self._get_defined_type_name(type_def)
                return self._decode_defined_type(data, offset, type_name)
            if "array" in type_def:
                return self._decode_array(data, offset, type_def["array"])
            if "vec" in type_def:
                return self._decode_vec(data, offset, type_def["vec"])
            if "option" in type_def:
                return self._decode_option(data, offset, type_def["option"])

        raise ValueError(f"Invalid or unknown type definition for decoding: {type_def}")

    def _decode_option(
        self, data: bytes, offset: int, inner_type: str | dict
    ) -> tuple[Any, int]:
        """Decode Anchor's native option type: a 1-byte tag, then the value if Some."""
        tag = struct.unpack_from("<B", data, offset)[0]
        offset += OPTION_PREFIX_SIZE
        if tag == 0:
            return None, offset
        if tag != 1:
            raise ValueError(f"Invalid option tag {tag}")  # noqa: TRY003
        return self._decode_type(data, offset, inner_type)

    def _decode_array(
        self, data: bytes, offset: int, array_def: list
    ) -> tuple[list[Any], int]:
        """Decode fixed-size array types."""
        element_type, array_length = array_def
        array_data = []
        for _ in range(array_length):
            value, offset = self._decode_type(data, offset, element_type)
            array_data.append(value)
        return array_data, offset

    def _decode_vec(
        self, data: bytes, offset: int, element_type: str | dict
    ) -> tuple[list[Any], int]:
        """Decode Borsh's variable-length vec: a u32 count, then the elements."""
        (count,) = struct.unpack_from("<I", data, offset)
        offset += VEC_LENGTH_PREFIX_SIZE
        values = []
        for _ in range(count):
            value, offset = self._decode_type(data, offset, element_type)
            values.append(value)
        return values, offset

    def _decode_primitive(
        self, data: bytes, offset: int, type_name: str
    ) -> tuple[Any, int]:
        """Decode primitive types."""
        if type_name not in self._PRIMITIVE_TYPE_INFO:
            raise ValueError(f"Unknown primitive type: {type_name}")

        if type_name == "string":
            length = struct.unpack_from("<I", data, offset)[0]
            offset += STRING_LENGTH_PREFIX_SIZE
            value = data[offset : offset + length].decode("utf-8")
            return value, offset + length

        if type_name == "pubkey":
            end = offset + PUBLIC_KEY_SIZE
            value = base58.b58encode(data[offset:end]).decode("utf-8")
            return value, end

        # Handle all numeric and bool types from the map
        fmt, size = self._PRIMITIVE_TYPE_INFO[type_name]
        value = struct.unpack_from(fmt, data, offset)[0]
        return value, offset + size

    def _decode_defined_type(
        self, data: bytes, offset: int, type_name: str
    ) -> tuple[dict[str, Any], int]:
        """Decode user-defined types (structs and enums)."""
        if type_name not in self.types:
            raise ValueError(f"Unknown defined type: {type_name}")

        type_def = self.types[type_name]["type"]

        if type_def["kind"] == "struct":
            struct_data = {}
            for i, field in enumerate(type_def["fields"]):
                if isinstance(field, dict):
                    # Named field: {"name": "x", "type": "bool"}
                    value, offset = self._decode_type(data, offset, field["type"])
                    struct_data[field["name"]] = value
                else:
                    # Tuple struct field: just a type string like "bool"
                    value, offset = self._decode_type(data, offset, field)
                    struct_data[f"field_{i}"] = value
            return struct_data, offset

        if type_def["kind"] == "enum":
            variant_index = struct.unpack_from("<B", data, offset)[0]
            offset += ENUM_DISCRIMINATOR_SIZE

            variants = type_def["variants"]
            if variant_index >= len(variants):
                raise ValueError(
                    f"Invalid enum variant index {variant_index} for type {type_name}"
                )

            variant = variants[variant_index]
            result = {"variant": variant["name"]}
            variant_fields = variant.get("fields", [])

            if variant_fields:
                # Check if it's a struct variant (fields are dicts) or tuple variant (fields are strings/dicts)
                if isinstance(variant_fields[0], dict):
                    struct_data = {}
                    for field in variant_fields:
                        value, offset = self._decode_type(data, offset, field["type"])
                        struct_data[field["name"]] = value
                    result["data"] = struct_data
                else:  # Tuple variant
                    tuple_data = []
                    for field_type in variant_fields:
                        value, offset = self._decode_type(data, offset, field_type)
                        tuple_data.append(value)
                    result["data"] = tuple_data

            return result, offset

        raise ValueError(f"Unsupported type kind for decoding: {type_def['kind']}")


def load_idl_parser(idl_path: str, verbose: bool = False) -> IDLParser:
    """Convenience function to load an IDL parser.

    Args:
        idl_path: Path to the IDL JSON file
        verbose: Whether to print debug information

    Returns:
        Initialized IDLParser instance
    """
    return IDLParser(idl_path, verbose)
