import azure.functions as func
import logging
import os
import json
from azure.identity import DefaultAzureCredential
from azure.mgmt.network import NetworkManagementClient
from azure.mgmt.compute import ComputeManagementClient

app = func.FunctionApp()

# Configuration from Application Settings
VTAP_RESOURCE_ID = os.environ.get("VTAP_RESOURCE_ID")
TARGET_TAG_KEY = os.environ.get("TARGET_TAG_KEY", "vtap-enabled")
TARGET_TAG_VALUE = os.environ.get("TARGET_TAG_VALUE", "true")
SUBSCRIPTION_ID = os.environ.get("AZURE_SUBSCRIPTION_ID")


# ===== TAP ALL VMS =====
@app.route(route="vtap_apply", auth_level=func.AuthLevel.FUNCTION)
def vtap_http_automation(req: func.HttpRequest) -> func.HttpResponse:
    """
    HTTP-triggered function to scan all VMs with the target tag and apply VTAP.
    Call this function via HTTP GET or POST.
    """
    logging.info('VTAP automation function triggered via HTTP')
    
    if not VTAP_RESOURCE_ID:
        error_msg = "VTAP_RESOURCE_ID not configured in application settings"
        logging.error(error_msg)
        return func.HttpResponse(
            json.dumps({"error": error_msg}),
            mimetype="application/json",
            status_code=500
        )
    
    if not SUBSCRIPTION_ID:
        error_msg = "AZURE_SUBSCRIPTION_ID not configured in application settings"
        logging.error(error_msg)
        return func.HttpResponse(
            json.dumps({"error": error_msg}),
            mimetype="application/json",
            status_code=500
        )
    
    resource_group_filter = None
    try:
        req_body = req.get_json()
        resource_group_filter = req_body.get('resource_group')
    except ValueError:
        pass
    
    if not resource_group_filter:
        resource_group_filter = req.params.get('resource_group')
    
    try:
        credential = DefaultAzureCredential()
        compute_client = ComputeManagementClient(credential, SUBSCRIPTION_ID)
        network_client = NetworkManagementClient(credential, SUBSCRIPTION_ID)
        
        if resource_group_filter:
            logging.info(f"Scanning VMs in resource group: {resource_group_filter}")
            vms = list(compute_client.virtual_machines.list(resource_group_name=resource_group_filter))
            scope = f"resource group '{resource_group_filter}'"
        else:
            logging.info(f"Scanning all VMs in subscription")
            vms = list(compute_client.virtual_machines.list_all())
            scope = "entire subscription"
        
        logging.info(f"Found {len(vms)} total VMs in {scope}")
        
        results = {
            "scope": scope,
            "total_vms": len(vms),
            "matching_vms": 0,
            "processed_vms": 0,
            "skipped_vms": 0,
            "error_vms": 0,
            "processed_vm_details": [],
            "skipped_vm_details": [],
            "error_vm_details": []
        }
        
        for vm in vms:
            try:
                if vm.tags and vm.tags.get(TARGET_TAG_KEY) == TARGET_TAG_VALUE:
                    results["matching_vms"] += 1
                    logging.info(f"Processing VM: {vm.name} (matches tag)")
                    
                    vm_parts = vm.id.split('/')
                    vm_resource_group = vm_parts[4]
                    
                    vtap_applied = apply_vtap_to_vm_nics(vm, network_client, vm_resource_group)
                    
                    if vtap_applied:
                        results["processed_vms"] += 1
                        results["processed_vm_details"].append({
                            "name": vm.name,
                            "resource_group": vm_resource_group,
                            "status": "VTAP applied"
                        })
                        logging.info(f"✓ Successfully processed VM: {vm.name}")
                    else:
                        results["skipped_vms"] += 1
                        results["skipped_vm_details"].append({
                            "name": vm.name,
                            "resource_group": vm_resource_group,
                            "status": "VTAP already configured"
                        })
                        logging.info(f"○ Skipped VM (VTAP already configured): {vm.name}")
                else:
                    logging.debug(f"Skipping VM {vm.name} (no matching tag)")
            
            except Exception as e:
                results["error_vms"] += 1
                vm_parts = vm.id.split('/')
                vm_resource_group = vm_parts[4]
                results["error_vm_details"].append({
                    "name": vm.name,
                    "resource_group": vm_resource_group,
                    "error": str(e)
                })
                logging.error(f"Error processing VM {vm.name}: {str(e)}")
        
        logging.info("=" * 60)
        logging.info(f"VTAP Automation Summary:")
        logging.info(f"  Scope: {scope}")
        logging.info(f"  Total VMs scanned: {results['total_vms']}")
        logging.info(f"  VMs with matching tag: {results['matching_vms']}")
        logging.info(f"  VMs processed (VTAP applied): {results['processed_vms']}")
        logging.info(f"  VMs skipped (already configured): {results['skipped_vms']}")
        logging.info(f"  VMs with errors: {results['error_vms']}")
        logging.info("=" * 60)
        
        return func.HttpResponse(
            json.dumps(results, indent=2),
            mimetype="application/json",
            status_code=200
        )
        
    except Exception as e:
        error_msg = f"Fatal error in VTAP automation: {str(e)}"
        logging.error(error_msg)
        return func.HttpResponse(
            json.dumps({"error": error_msg}),
            mimetype="application/json",
            status_code=500
        )


# ===== TAP VM BASED ON EVENT GRID TRIGGER ====
@app.event_grid_trigger(arg_name="azeventgrid")
def vtap_eventgrid_automation(azeventgrid: func.EventGridEvent):
    """
    Event Grid triggered function - automatically runs when a VM is created or updated.
    Checks if the VM has the target tag and applies VTAP if needed.
    """
    logging.info(f"Event Grid trigger fired: {azeventgrid.event_type}")
    
    # Only process VM write/create events
    if azeventgrid.event_type not in ["Microsoft.Resources.ResourceWriteSuccess"]:
        logging.info(f"Skipping event type: {azeventgrid.event_type}")
        return
    
    event_data = azeventgrid.get_json()
    resource_uri = event_data.get("resourceUri", "")
    
    # Only process Virtual Machine resources
    if "Microsoft.Compute/virtualMachines" not in resource_uri:
        logging.info(f"Skipping non-VM resource: {resource_uri}")
        return
    
    # Parse resource details
    resource_parts = resource_uri.split('/')
    subscription_id = resource_parts[2]
    resource_group = resource_parts[4]
    vm_name = resource_parts[-1]
    
    logging.info(f"Processing VM creation/update event for: {vm_name} in RG: {resource_group}")
    
    if not VTAP_RESOURCE_ID:
        logging.error("VTAP_RESOURCE_ID not configured")
        return
    
    try:
        # Initialize Azure clients
        credential = DefaultAzureCredential()
        compute_client = ComputeManagementClient(credential, subscription_id)
        network_client = NetworkManagementClient(credential, subscription_id)
        
        # Get VM details
        vm = compute_client.virtual_machines.get(resource_group, vm_name)
        
        # Check if VM has the target tag
        if vm.tags and vm.tags.get(TARGET_TAG_KEY) == TARGET_TAG_VALUE:
            logging.info(f"VM {vm_name} has tag {TARGET_TAG_KEY}={TARGET_TAG_VALUE}")
            
            # Apply VTAP to VM's NICs
            vtap_applied = apply_vtap_to_vm_nics(vm, network_client, resource_group)
            
            if vtap_applied:
                logging.info(f"✓ Successfully applied VTAP to VM: {vm_name}")
            else:
                logging.info(f"○ VTAP already configured on VM: {vm_name}")
        else:
            logging.info(f"VM {vm_name} does not have matching tag (tag: {vm.tags})")
    
    except Exception as e:
        logging.error(f"Error processing VM {vm_name}: {str(e)}")


# ===== SHARED HELPER FUNCTION (KEEP THIS) =====
def apply_vtap_to_vm_nics(vm, network_client, resource_group):
    """
    Apply VTAP configuration to all NICs on a VM.
    Returns True if VTAP was applied, False if already configured.
    """
    if not VTAP_RESOURCE_ID:
        raise ValueError("VTAP_RESOURCE_ID not configured")
    
    vtap_applied = False
    
    for nic_ref in vm.network_profile.network_interfaces:
        nic_id = nic_ref.id
        nic_parts = nic_id.split('/')
        nic_rg = nic_parts[4]
        nic_name = nic_parts[-1]
        
        logging.info(f"  Checking NIC: {nic_name}")
        
        try:
            # Check existing TAP configurations
            existing_taps = list(network_client.network_interface_tap_configurations.list(nic_rg, nic_name))
            
            # Check if our VTAP is already configured
            for tap in existing_taps:
                if tap.virtual_network_tap and tap.virtual_network_tap.id == VTAP_RESOURCE_ID:
                    logging.info(f"  → VTAP already configured on NIC: {nic_name}")
                    return False  # Already configured
            
            # Create TAP configuration
            tap_config_name = f"vtap-config-{vm.name}"
            tap_config_params = {
                "virtual_network_tap": {
                    "id": VTAP_RESOURCE_ID
                }
            }
            
            logging.info(f"  → Creating VTAP config '{tap_config_name}' on NIC '{nic_name}'")
            
            poller = network_client.network_interface_tap_configurations.begin_create_or_update(
                nic_rg,
                nic_name,
                tap_config_name,
                tap_config_params
            )
            
            result = poller.result()
            logging.info(f"  → Successfully created VTAP configuration: {result.name}")
            vtap_applied = True
        
        except Exception as e:
            logging.error(f"  → Failed to apply VTAP to NIC {nic_name}: {str(e)}")
            raise
    
    return vtap_applied